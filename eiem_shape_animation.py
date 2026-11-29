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
    from . import eiem_animation_ui as animation_ui, eiem_vmd_face, eiem_vmd_retarget
else:
    import eiem_animation_ui as animation_ui
    import eiem_vmd_face
    import eiem_vmd_retarget

SHARED_FIELDS=('label','enabled','start','end','loop','autoplay','speed','speed_variable','sample_rate','hotkey')
_syncing=False

def runtime_identity(clip):
    return getattr(clip,'runtime_id','') or clip.identity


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
        if obj.type not in {'ARMATURE','EMPTY'}: continue
        clips=[c for c in getattr(obj,'eiem_bone_animations',()) if c.identity==identity]
        if len(clips)>1: raise ValueError('骨架包含重复播放组：'+obj.name)
        if clips: members.append((obj,clips[0]))
    return members

def all_groups():
    groups={}
    for mesh in bpy.data.meshes:
        for clip in getattr(mesh,'eiem_shape_animations',()):
            if clip.identity and clip.identity not in groups: groups[clip.identity]=clip
    for obj in bpy.data.objects:
        for clip in getattr(obj,'eiem_bone_animations',()):
            if clip.identity and clip.identity not in groups: groups[clip.identity]=clip
    for material in bpy.data.materials:
        for clip in getattr(material,'eiem_material_animations',()):
            if clip.identity and clip.identity not in groups: groups[clip.identity]=clip
    return sorted(groups.values(),key=lambda c:(c.label.casefold(),c.identity))

def material_group_members(identity):
    return [(material,clip) for material in sorted(bpy.data.materials,key=lambda item:item.name.casefold())
            for clip in getattr(material,'eiem_material_animations',()) if clip.identity==identity]


def source_actions(identity):
    actions={clip.action for _owner,clip in group_members(identity)+bone_group_members(identity)
             if clip.action}
    actions.update(action for material,clip in material_group_members(identity)
                   if (binding:=_addon.material_animation.resolve_source_action(material,clip))
                   and (action:=binding[0]))
    return actions

def face_curves(obj,clip):
    return (eiem_vmd_face.native_curves(curves(clip.action,clip.slot_handle,'OBJECT'))
            if obj.type=='ARMATURE' else {})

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
    for material in dict.fromkeys(m for m,_clip in material_group_members(identity)):
        animation=material.animation_data
        for clip,track in _addon.material_animation.action_tracks(material,strict=False):
            if clip.identity!=identity:continue
            name=track['source_key'].split('.',1)[-1] or track['property']
            binding=_addon.material_animation.resolve_source_action(material,clip)
            rows.append(dict(kind='MATERIAL',owner=material,clip=clip,name=name,
                             action=binding[0] if binding else None))
    return rows

def selected_channel_plan(objects,identity='',source_action=None,allow_external=False,include_materials=True):
    """Validate all selected channel sources before changing any animation."""
    objects=list(objects);plan=[]
    shape_members={owner.data.as_pointer():clip for owner,clip in group_members(identity)} if identity else {}
    bone_members={owner.as_pointer():clip for owner,clip in bone_group_members(identity)} if identity else {}
    for obj in unique_meshes(objects):
        keys=obj.data.shape_keys;animation=keys.animation_data if keys else None
        if (animation and animation.action
                and (source_action is None or animation.action==source_action)):
            descriptor=current_descriptor(obj,allow_external=allow_external)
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
        animation=obj.animation_data
        if (obj.type in {'ARMATURE','EMPTY'} and animation and animation.action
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
    materials={slot.material for obj in objects if include_materials and obj.type=='MESH'
               for slot in obj.material_slots if slot.material}
    for material in sorted(materials,key=lambda item:item.name.casefold()):
        if not material.animation_data or not material.animation_data.action:continue
        if source_action is not None and material.animation_data.action!=source_action:continue
        tracks=_addon.material_animation.discover_action_tracks(material)
        existing={(clip.source_path,clip.property) for clip in material.eiem_material_animations
                  if clip.identity==identity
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
            else:_addon.material_animation.import_action(owner,identity,settings,tracks=row['tracks'])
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
    plan=selected_channel_plan(objects,source_action=source_action,allow_external=True)
    if not plan:raise ValueError('所选对象没有可加入的 Action 关键帧')
    if new_group:return create_action_from_plan(plan)
    actions={row['action'] for row in plan}
    existing=[clip for clip in all_groups() if actions & source_actions(clip.identity)]
    if len(existing)>1:raise ValueError('所选 Action 已属于多个动画组，请先选择要添加到的动画组')
    if existing:
        clip=existing[0]
        plan=selected_channel_plan(objects,clip.identity,source_action=source_action,allow_external=True)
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
    plan=selected_channel_plan(objects,clip.identity,allow_external=True)
    if not plan:return 0
    return apply_channel_plan(plan,clip.identity,group_settings(clip))


def bind_source_actions(identity):
    """Bind the editable source slots, independently of temporary playback."""
    planned=[]
    members=[(obj,clip) for obj,clip in bone_group_members(identity)]
    members.extend((obj.data.shape_keys,clip) for obj,clip in group_members(identity))
    for target,member in members:
        action=member.action
        slot=next((slot for slot in action.slots if slot.handle==member.slot_handle),None) if action else None
        if not target or not slot:raise ValueError('源 Action 或插槽已丢失')
        planned.append((target,action,slot))
    for target,action,slot in planned:
        animation=target.animation_data_create()
        animation.action=action
        animation.action_slot=slot

def action_source_objects(action):
    """Find real users of an Action; resolving bindings is an explicit UI action."""
    result=[]
    for obj in bpy.data.objects:
        targets=[obj]
        if obj.type=='MESH':
            if obj.data.shape_keys:targets.append(obj.data.shape_keys)
            targets.extend(slot.material for slot in obj.material_slots if slot.material)
        if any(target.animation_data and target.animation_data.action==action for target in targets):
            result.append(obj)
    return result

def remove_action_channel(identity,kind,owner_name,channel_name):
    if kind=='MATERIAL':
        material=bpy.data.materials.get(owner_name)
        if material is None:raise ValueError('通道材质已删除')
        _addon.material_animation.remove_track(material,identity,channel_name)
        return
    members=group_members(identity) if kind=='SHAPE' else bone_group_members(identity)
    owner,clip=next(((obj,clip) for obj,clip in members if obj.name==owner_name),(None,None))
    if clip is None:raise ValueError('动作通道已删除')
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
        if 0<=index<len(clips): return clips[index]
    if not identity and obj and obj.type in {'ARMATURE','EMPTY'}:
        clips=obj.eiem_bone_animations;index=obj.eiem_bone_animation_index
        if 0<=index<len(clips): return clips[index]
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
    if obj.type not in {'ARMATURE','EMPTY'} or (obj.type=='ARMATURE' and not obj.data.bones): raise ValueError(obj.name+' 不是有效骨架/挂点')
    animation=obj.animation_data
    if not animation or not animation.action: raise ValueError(obj.name+'：请先给骨骼变换插入关键帧')
    local=SimpleNamespace(action=animation.action,
        slot_handle=getattr(getattr(animation,'action_slot',None),'handle',0))
    found=bone_curves(obj,local)
    if obj.type=='ARMATURE':
        found.update({name:[curve] for name,curve in
                      eiem_vmd_face.native_curves(curves(local.action,local.slot_handle,'OBJECT')).items()})
    if not found: raise ValueError(obj.name+' 的当前 Action 没有骨骼变换曲线')
    frames=[point.co.x for curves_for_bone in found.values()
            for curve in curves_for_bone for point in curve.keyframe_points]
    if not frames: raise ValueError(obj.name+' 的骨骼动作没有关键帧')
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
        if obj.type in {'ARMATURE','EMPTY'} and obj.as_pointer() not in seen:
            seen.add(obj.as_pointer());armatures.append(obj)
    if not members and not armatures: raise ValueError('请选择带动画的网格、骨架或挂点 Empty')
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
        if obj.type in {'ARMATURE','EMPTY'} and obj.as_pointer() not in current and obj.as_pointer() not in seen:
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
    if obj.type=='EMPTY':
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
        duration=(clip.end-clip.start)/fps;count=max(2,math.ceil(duration*clip.sample_rate)+1)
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

def export_bone_clips(obj,addon,skeleton_id,include_hotkeys=True):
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
        if not clip.enabled: continue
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
        count=max(2,math.ceil(duration*clip.sample_rate)+1)
        face_tracks={name:[min(1,max(0,float(curve.evaluate(clip.start+(clip.end-clip.start)*i/(count-1)))))
                           for i in range(count)] for name,curve in facial.items()}
        tracks={name:[] for name in selected}
        original_frame,original_subframe=scene.frame_current,scene.frame_subframe
        had_animation=obj.animation_data is not None
        animation=obj.animation_data_create()
        original_action=animation.action
        original_slot=getattr(animation,'action_slot',None)
        old_pose=[(obj.pose.bones[name],obj.pose.bones[name].matrix_basis.copy()) for name in selected]
        try:
            animation.action=clip.action
            if hasattr(clip.action,'slots'):
                slot=next((item for item in clip.action.slots
                           if item.handle==clip.slot_handle and item.target_id_type=='OBJECT'),None)
                if slot is None:raise ValueError('骨骼/挂点动画缺少匹配的 Action 插槽：'+clip.label)
                animation.action_slot=slot
            depsgraph=bpy.context.evaluated_depsgraph_get()
            for index in range(count if selected else 0):
                frame=clip.start+(clip.end-clip.start)*index/(count-1)
                whole=math.floor(frame);scene.frame_set(whole,subframe=frame-whole)
                depsgraph.update();evaluated=obj.evaluated_get(depsgraph)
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
                    sample=tuple(position)+(rotation.x,rotation.y,rotation.z,rotation.w)+tuple(scale)
                    if not all(math.isfinite(value) for value in sample):
                        raise ValueError('骨骼/挂点动画包含无效 TRS：'+name)
                    tracks[name].append(sample)
        finally:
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
    start: FloatProperty(name='起始帧',default=1,update=sync_settings)
    end: FloatProperty(name='结束帧',default=60,update=sync_settings)
    loop: BoolProperty(name='循环播放',default=True,update=sync_settings)
    autoplay: BoolProperty(name='初始自动播放',default=False,update=sync_settings)
    game_clock: BoolProperty(name='跟随游戏动作',description='按游戏当前动作相位播放骨骼及游戏表情')
    face_avatar_path: StringProperty(name='表情预览 Avatar JSON',subtype='FILE_PATH')
    speed: FloatProperty(name='默认倍率',default=1,min=.001,update=sync_settings)
    sample_rate: IntProperty(name='采样率',default=60,min=1,update=sync_settings)
    advanced: BoolProperty(name='更多设置',default=False)
    expanded: BoolProperty(name='展开骨骼频道',default=True)
    hotkey: StringProperty(name='游戏快捷键',update=sync_settings)
    channels: CollectionProperty(type=EFF_PG_animation_channel)

class EFF_OT_shape_animation(bpy.types.Operator):
    bl_idname='eiem.shape_animation';bl_label='从所选网格/骨架创建动画组';bl_options={'REGISTER','UNDO','INTERNAL'}
    remove: BoolProperty(default=False)
    refresh: BoolProperty(default=False)
    use_range: BoolProperty(default=False)
    target_name: StringProperty()
    def execute(self,context):
        try:
            clip=active_clip(context)
            if self.remove:
                stop_preview(context)
                if not clip: raise ValueError('请先选择播放组')
                remove_group(clip.identity);groups=all_groups();context.scene.eiem_animation_group=groups[0].identity if groups else ''
            elif self.use_range:
                if not clip: raise ValueError('请先选择播放组')
                frames=[p.co.x for member,c in group_members(clip.identity)
                        for curve in shape_curves(member,c).values() for p in curve.keyframe_points]
                frames.extend(p.co.x for member,c in bone_group_members(clip.identity)
                              for curves_for_bone in bone_curves(member,c).values()
                              for curve in curves_for_bone for p in curve.keyframe_points)
                for material,track in material_group_members(clip.identity):
                    if not track.source_path:continue
                    binding=_addon.material_animation.resolve_source_action(material,track)
                    if binding is None:continue
                    source,slot_handle=binding
                    curves=[curve for curve in _addon.material_animation.action_curves(material,source,slot_handle)
                            if curve.data_path==track.source_path]
                    frames.extend(point.co.x for curve in curves for point in curve.keyframe_points)
                if not frames:raise ValueError('所选动作没有动画关键帧')
                clip.start=min(frames);clip.end=max(max(frames),clip.start+1)
            elif self.refresh:
                if not clip: raise ValueError('请先选择播放组')
                obj=next((o for o,c in group_members(clip.identity) if o.name==self.target_name),None) if self.target_name else context.object
                if not obj or obj.type!='MESH': raise ValueError('请选择要读取频道的组内网格')
                local=member_clip(clip.identity,obj)
                if not local: raise ValueError('网格不在当前播放组')
                found=shape_curves(obj,local);local.channels.clear()
                for name in found: item=local.channels.add();item.name=name
            else:
                stop_preview(context)
                clip=create_group(context.selected_objects);set_active_group(context,clip.identity)
            return {'FINISHED'}
        except (ValueError,IndexError,AttributeError) as error: self.report({'ERROR'},str(error));return {'CANCELLED'}

class EFF_OT_animation_key(bpy.types.Operator):
    bl_idname='eiem.animation_key';bl_label='录制动画按键';bl_options={'REGISTER','UNDO'}
    def invoke(self,context,event):
        clip=active_clip(context)
        if not clip: return {'CANCELLED'}
        self.identity=clip.identity;context.window_manager.modal_handler_add(self);context.workspace.status_text_set(text='按一个游戏快捷键；Esc 取消');return {'RUNNING_MODAL'}
    def modal(self,context,event):
        if event.value!='PRESS' or event.type in {'LEFT_CTRL','RIGHT_CTRL','LEFT_ALT','RIGHT_ALT','LEFT_SHIFT','RIGHT_SHIFT'}:return {'RUNNING_MODAL'}
        if event.type=='ESC':context.workspace.status_text_set(text=None);return {'CANCELLED'}
        try:
            key=_addon.switch_key_from_event(event);key=_addon.validate_switch_key(key)
            clip=next((c for c in all_groups() if c.identity==self.identity),None)
            if not clip: context.workspace.status_text_set(text=None);return {'CANCELLED'}
            clip.hotkey=key
        except (ValueError,IndexError) as error:self.report({'WARNING'},str(error));return {'RUNNING_MODAL'}
        context.workspace.status_text_set(text=None);return {'FINISHED'}


class EFF_OT_animation_group_select(bpy.types.Operator):
    bl_idname='eiem.animation_group_select';bl_label='选择 EFF 动作'
    identity: StringProperty()
    def execute(self,context):
        try:set_active_group(context,self.identity);return {'FINISHED'}
        except ValueError as error:self.report({'ERROR'},str(error));return {'CANCELLED'}

class EFF_OT_animation_members(bpy.types.Operator):
    bl_idname='eiem.animation_members';bl_label='形态动画组网格';bl_options={'REGISTER','UNDO','INTERNAL'}
    operation: EnumProperty(items=[('ADD','加入选中网格',''),('SELECT','选中全部成员',''),('EDIT','编辑此网格',''),('REMOVE','移出播放组',''),('ADD_BONES','加入选中骨架/挂点',''),('EDIT_BONE','编辑此骨架',''),('REMOVE_BONE','移出此骨架','')])
    target_name: StringProperty()
    def execute(self,context):
        try:
            clip=active_clip(context)
            if not clip: raise ValueError('请先选择播放组')
            members=group_members(clip.identity)
            bone_members=bone_group_members(clip.identity)
            target=next((o for o,c in members if o.name==self.target_name),None)
            bone_target=next((o for o,c in bone_members if o.name==self.target_name),None)
            if self.operation=='ADD':
                stop_preview(context)
                count=add_members(clip,context.selected_objects)
                self.report({'INFO'},'已加入 '+str(count)+' 个网格；共用当前播放范围')
            elif self.operation=='SELECT':
                targets={o.data.as_pointer() for o,c in members}
                bone_targets={o.as_pointer() for o,c in bone_members}
                for o in context.view_layer.objects:
                    o.select_set((o.type=='MESH' and o.data.as_pointer() in targets) or
                                 (o.type in {'ARMATURE','EMPTY'} and o.as_pointer() in bone_targets))
            elif self.operation=='EDIT':
                if not target or target.name not in context.view_layer.objects: raise ValueError('该网格不在当前视图层')
                target.select_set(True);context.view_layer.objects.active=target
                target.data.eiem_shape_animation_index=next(i for i,c in enumerate(target.data.eiem_shape_animations) if c.identity==clip.identity)
            elif self.operation=='REMOVE':
                if not target: raise ValueError('播放组网格已删除')
                stop_preview(context);remove_member(target,clip.identity)
            elif self.operation=='ADD_BONES':
                stop_preview(context)
                count=add_bone_members(clip,context.selected_objects)
                self.report({'INFO'},'已加入 '+str(count)+' 个骨架；共用当前时间轴')
            elif self.operation=='EDIT_BONE':
                if not bone_target or bone_target.name not in context.view_layer.objects: raise ValueError('该骨架不在当前视图层')
                bone_target.select_set(True);context.view_layer.objects.active=bone_target
                bone_target.eiem_bone_animation_index=next(i for i,c in enumerate(bone_target.eiem_bone_animations) if c.identity==clip.identity)
            elif self.operation=='REMOVE_BONE':
                if not bone_target: raise ValueError('播放组骨架已删除')
                stop_preview(context);remove_bone_member(bone_target,clip.identity)
            return {'FINISHED'}
        except (ValueError,IndexError,AttributeError,StopIteration) as error: self.report({'ERROR'},str(error));return {'CANCELLED'}

def stop_preview(context):
    cls=EFF_OT_animation_preview;saved=cls._saved
    if not saved: return
    if context.screen and context.screen.is_animation_playing: bpy.ops.screen.animation_cancel(restore_frame=False)
    for record in saved['members']:
        target=record['target'];anim=target.animation_data
        if anim:
            anim.action=record['action']
            if record['action'] and record['slot']: anim.action_slot=record['slot']
        if not record['had_animation']: target.animation_data_clear()
    scene=saved['scene'];scene.frame_start=saved['start'];scene.frame_end=saved['end'];scene.frame_set(saved['frame'],subframe=saved['subframe'])
    for record in saved['members']:
        for key,value in record.get('values',()): key.value=value
        for bone,matrix in record.get('pose',()): bone.matrix_basis=matrix
    bpy.data.actions.remove(saved['preview']);cls._saved=None


def copy_preview_curve(target, source, start, speed, source_frames):
    if source.keyframe_points and not source.modifiers and not source.sampled_points:
        curve=target.new_from_fcurve(source)
        for point in curve.keyframe_points:
            left, right=point.handle_left.copy(), point.handle_right.copy()
            point.handle_left_type=point.handle_right_type='FREE'
            point.co.x=1+(point.co.x-start)/speed
            point.handle_left=(1+(left.x-start)/speed,left.y)
            point.handle_right=(1+(right.x-start)/speed,right.y)
    else:
        curve=target.new(data_path=source.data_path,index=source.array_index)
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
        if obj.type=='ARMATURE' and member.face_avatar_path:
            native=face_curves(obj,member)
            if native:
                plan=eiem_vmd_face.face_plan(bpy.path.abspath(member.face_avatar_path),native,
                    eiem_vmd_retarget.source_bones(obj),_addon.unity_transform_matrix_to_blender_basis())
                facial=eiem_vmd_face.sample_face(native,plan,source_frames)
                if set(found)&facial.keys():raise ValueError('身体和表情动画包含重复骨骼')
        if not selected and not facial:continue
        if obj.as_pointer() in seen: raise ValueError('动画组重复包含同一对象：'+obj.name)
        seen.add(obj.as_pointer());planned_bones.append((obj,found,selected,facial))
    if not planned and not planned_bones: raise ValueError('播放组没有形态键或骨骼/挂点轨道可供离线预览')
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
        scene.frame_start=1;scene.frame_end=math.ceil(1+duration_frames);scene.frame_set(1)
        if context.screen and not context.screen.is_animation_playing: bpy.ops.screen.animation_play()
    except Exception:
        stop_preview(context);raise

class EFF_OT_animation_preview(bpy.types.Operator):
    bl_options={'INTERNAL'}
    bl_idname='eiem.animation_preview';bl_label='预览动画组'
    stop: BoolProperty(default=False)
    _saved=None
    def execute(self,context):
        try:
            if self.stop:
                stop_preview(context)
                return {'FINISHED'}
            clip=active_clip(context)
            if not clip: raise ValueError('请先选择播放组')
            start_preview(context,clip)
            return {'FINISHED'}
        except (ValueError,IndexError,AttributeError,StopIteration) as error:self.report({'ERROR'},str(error));return {'CANCELLED'}


class EFF_PT_shape_animation(bpy.types.Panel):
    bl_label='EFF 动画';bl_idname='EFF_PT_shape_animation';bl_space_type='VIEW_3D';bl_region_type='UI';bl_category='EFF'
    @classmethod
    def poll(cls,context):return context.scene is not None
    def draw(self,context):
        _addon.draw_bone_retargets(self.layout,context)
        animation_ui.draw(self.layout,context,sys.modules[__name__])


_classes=(EFF_PG_animation_channel,EFF_PG_shape_animation,EFF_PG_bone_animation,EFF_OT_shape_animation,EFF_OT_animation_key,EFF_OT_animation_group_select,EFF_OT_animation_members,EFF_OT_animation_preview,EFF_PT_shape_animation)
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
def unregister():
    if EFF_OT_animation_preview._saved:
        bpy.ops.eiem.animation_preview(stop=True)
    del bpy.types.Object.eiem_bone_animation_index;del bpy.types.Object.eiem_bone_animations
    del bpy.types.Mesh.eiem_shape_animation_index;del bpy.types.Mesh.eiem_shape_animations
    del bpy.types.Scene.eiem_animation_group
    for cls in reversed(_classes):bpy.utils.unregister_class(cls)
    animation_ui.unregister()
