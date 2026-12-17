"""Action selection, preview and export settings for EFF animations."""
import bpy
from bpy.props import BoolProperty, EnumProperty, IntProperty, StringProperty
if __package__:
    from . import eiem_animation, eiem_face_rig, eiem_vmd_face
    from .eiem_vmd_import import (EFF_OT_batch_retarget_vmd, EFF_OT_extract_overlay_action,
                                  EFF_OT_import_vmd, EFF_OT_import_vmd_camera, EFF_OT_import_vmd_dance)
else:
    import eiem_animation
    import eiem_face_rig
    import eiem_vmd_face
    from eiem_vmd_import import (EFF_OT_batch_retarget_vmd, EFF_OT_extract_overlay_action,
                                 EFF_OT_import_vmd, EFF_OT_import_vmd_camera, EFF_OT_import_vmd_dance)

_animation=None


def binding_sources(operator, _context, query):
    return [name for name in _animation.target_sources(operator.identity, operator.kind)
            if query.casefold() in name.casefold()]


def binding_parameters(operator, _context, query):
    material = bpy.data.materials.get(operator.owner_name)
    if material is None:
        return []
    return sorted({track['property'] for _, track in
                   _animation.source_material_tracks(material, operator.identity)
                   if query.casefold() in track['property'].casefold()})


def remove_animation_references(model, identity):
    for scene in bpy.data.scenes:
        if not scene.is_editable:
            continue
        model._addon.remove_animation_from_export_list(scene, identity)
        commands = scene.eiem_shortcut_commands
        for index in reversed(range(len(commands))):
            if commands[index].kind == 'ANIMATION' and commands[index].target == identity:
                commands.remove(index)


def _active_face_avatar_path(context):
    if _animation is not None:
        clip = _animation.active_clip(context)
        if clip is not None:
            for owner, member in _animation.bone_group_members(clip.identity):
                if owner.type == 'ARMATURE' and member.face_avatar_path:
                    return bpy.path.abspath(member.face_avatar_path)
    return ''


def face_control_search(_operator, context, query):
    controls = eiem_vmd_face.available_controls(_active_face_avatar_path(context))
    needle = query.casefold()
    return [name for name in controls if needle in name.casefold()]


def _face_target_armature(context):
    try:
        rig = eiem_animation.target_armature(context)
        return rig if rig and rig.type == 'ARMATURE' and not rig.library and not rig.data.library else None
    except ValueError:
        return None


class EFF_OT_face_control(bpy.types.Operator):
    bl_idname = 'eiem.face_control'
    bl_label = '游戏表情通道'
    bl_options = {'UNDO', 'INTERNAL'}
    operation: EnumProperty(items=(
        ('ADD', '添加表情通道', '在骨架上添加原生游戏表情权重滑块（0–1）'),
        ('ADD_COMMON', '添加常用眨眼与口型', '一键添加眨眼与あいうえお原生表情滑块'),
        ('KEYFRAME', '插入关键帧', '在当前帧为指定表情通道插入关键帧'),
        ('KEYFRAME_ALL', '全部表情插帧', '在当前帧为骨架上所有 EFF 表情滑块插入关键帧'),
        ('RESET_ALL', '归零全部表情', '将骨架上所有 EFF 表情滑块重置为 0'),
        ('REMOVE', '移除表情滑块', '从骨架移除该自定义表情属性（不影响已有 Action 关键帧）'),
    ))
    control_name: StringProperty(name='表情通道', search=face_control_search, options={'SKIP_SAVE'})
    mirror_pair: BoolProperty(name='同时添加左右对称通道', default=True, options={'SKIP_SAVE'})

    def invoke(self, context, _event):
        if self.operation == 'ADD' and not self.control_name:
            return context.window_manager.invoke_props_dialog(self, title='添加原生游戏表情通道')
        return self.execute(context)

    def draw(self, _context):
        self.layout.prop(self, 'control_name')
        self.layout.prop(self, 'mirror_pair')

    def execute(self, context):
        try:
            rig = _face_target_armature(context)
            if rig is None:
                raise ValueError('请先选中一个本地角色骨架或绑定到该骨架的网格')
            if self.operation == 'ADD':
                name = self.control_name.strip()
                if not name:
                    raise ValueError('请选择或输入一个原生表情通道名（如 eye_happy_m_L_ctrl）')
                added = [name]
                eiem_vmd_face.ensure_property(rig, name)
                if self.mirror_pair:
                    other = eiem_vmd_face.mirror_control(name)
                    if other:
                        eiem_vmd_face.ensure_property(rig, other)
                        added.append(other)
                self.report({'INFO'}, '已添加表情通道：' + '、'.join(added))
            elif self.operation == 'ADD_COMMON':
                common = (
                    'eye_thinkcloseeyes_a_L_ctrl', 'eye_thinkcloseeyes_a_R_ctrl',
                    'eye_happy_m_L_ctrl', 'eye_happy_m_R_ctrl',
                    'mouth_a_normal_ctrl', 'mouth_i_normal_ctrl', 'mouth_u_normal_ctrl',
                    'mouth_e_normal_ctrl', 'mouth_o_normal_ctrl', 'mouth_happy_m_ctrl',
                )
                for name in common:
                    eiem_vmd_face.ensure_property(rig, name)
                self.report({'INFO'}, f'已添加 {len(common)} 个常用游戏表情通道')
            elif self.operation == 'KEYFRAME':
                name = self.control_name.strip()
                eiem_vmd_face.ensure_property(rig, name)
                rig.keyframe_insert(data_path=eiem_vmd_face.control_path(name),
                                    frame=context.scene.frame_current, group='游戏表情')
            elif self.operation == 'KEYFRAME_ALL':
                props = eiem_vmd_face.rig_face_properties(rig)
                if not props:
                    raise ValueError('当前骨架尚未添加任何 EFF 表情通道')
                frame = context.scene.frame_current
                for name, _key in props:
                    rig.keyframe_insert(data_path=eiem_vmd_face.control_path(name),
                                        frame=frame, group='游戏表情')
                self.report({'INFO'}, f'已在第 {frame} 帧插入 {len(props)} 条表情关键帧')
            elif self.operation == 'RESET_ALL':
                for _name, key in eiem_vmd_face.rig_face_properties(rig):
                    rig[key] = 0.0
                if eiem_face_rig.has_avatar(rig):
                    eiem_face_rig.evaluate_rig(rig, force=True, allow_mirror=False)
                rig.update_tag()
            elif self.operation == 'REMOVE':
                key = eiem_vmd_face.CONTROL_PREFIX + self.control_name.strip()
                if key in rig:
                    del rig[key]
                    rig.update_tag()
            return {'FINISHED'}
        except (ValueError, KeyError, RuntimeError, TypeError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


class EFF_OT_animation(bpy.types.Operator):
    bl_idname='eiem.animation'
    bl_label='编辑动画'
    bl_options={'UNDO','INTERNAL'}
    operation:EnumProperty(items=(('ATTACH_SELECTED','加入所选对象的 Action','将所选对象绑定的 Action 加入一段合播动画'),
        ('ADD','加入所选对象','将所选对象当前绑定的 Action 合入当前动画'),
        ('BIND_TARGETS','绑定所选目标','让所选对象使用现有曲线，无需复制关键帧'),
        ('PACKAGE','加入 Mod 包列表','将当前动画与它在场景中的网格、骨架一起加入 Mod 包列表'),
        ('IMPORT','加入 Action','使用已有 Action 的实际绑定对象'),
        ('SELECT','选择动画','查看这段动画的导出设置'),
        ('EDIT','编辑 Action','将源 Action 绑定到对象以编辑关键帧'),
        ('FIT_RANGE','使用关键帧范围','从动画实际绑定的曲线读取起止帧'),
        ('REMOVE','移除动作','保留源 Action 与关键帧，移除其 EFF 导出配置'),
        ('REMOVE_CHANNEL','移除通道','从当前动作移除此通道')))
    action_name:StringProperty(options={'HIDDEN'})
    switch_group:StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    identity:StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    kind:EnumProperty(name='目标类型', items=(
        ('MATERIAL','材质','匹配所选网格上的同名、同类型 Shader 参数'),
        ('SHAPE','形态键','匹配所选网格上的同名形态键'),
        ('BONE','骨架','匹配所选骨架上的同名骨骼'),
        ('FACE','表情','')), options={'SKIP_SAVE'})
    owner_name:StringProperty(name='曲线来源', search=binding_sources, options={'SKIP_SAVE'})
    parameter:StringProperty(name='Shader 参数', description='留空将绑定所有兼容的源参数',
                             search=binding_parameters, options={'SKIP_SAVE'})
    channel_name:StringProperty(options={'HIDDEN'})

    def invoke(self, context, _event):
        if self.operation == 'BIND_TARGETS':
            if not self.owner_name:
                sources = _animation.target_sources(self.identity, self.kind)
                if len(sources) == 1:
                    self.owner_name = next(iter(sources))
            return context.window_manager.invoke_props_dialog(self, title='绑定所选目标')
        if self.operation == 'IMPORT' and not self.action_name:
            return context.window_manager.invoke_props_dialog(self)
        return self.execute(context)

    def draw(self, context):
        if self.operation == 'BIND_TARGETS':
            self.layout.prop(self, 'kind', text='绑定类型')
            self.layout.prop(self, 'owner_name')
            if self.kind == 'MATERIAL':
                self.layout.prop(self, 'parameter')
                self.layout.label(text='参数留空时，绑定源材质中所有兼容的已动画化参数。')
            self.layout.label(text=f'当前选中 {len(context.selected_objects)} 个对象')
        else:
            self.layout.prop_search(self, 'action_name', bpy.data, 'actions', text='源 Action')

    def execute(self,context):
        try:
            model=_animation
            if self.operation == 'SELECT':
                model.set_active_group(context, self.identity)
                return {'FINISHED'}
            model.stop_preview(context)
            clip=(next((item for item in model.all_groups()
                        if item.identity==self.identity),None) if self.identity
                  else model.active_clip(context))
            if self.operation in {'ATTACH_SELECTED','IMPORT'}:
                switch_ui = model._addon.shortcut_ui
                group = switch_ui.require_group(context.scene, self.switch_group) if self.switch_group else None
                action=bpy.data.actions.get(self.action_name) if self.operation=='IMPORT' else None
                if self.operation=='IMPORT' and action is None:raise ValueError('Action 已删除')
                objects=model.action_source_objects(action) if action else context.selected_objects
                clip=model.create_action(objects,source_action=action,new_group=self.operation=='ATTACH_SELECTED')
                model.set_active_group(context,clip.identity)
                if group is not None:
                    switch_ui.add_operation(context.scene,group,'ANIMATION',clip.identity)
            elif self.operation=='ADD':
                if clip is None:raise ValueError('请先选择动作')
                count=model.add_action_channels(clip,context.selected_objects)
                if count:
                    self.report({'INFO'},'已将所选对象的 Action 合入当前动画')
            elif self.operation == 'BIND_TARGETS':
                if clip is None:
                    raise ValueError('请先选择动画')
                if self.kind not in {'MATERIAL', 'SHAPE', 'BONE'}:
                    raise ValueError('请选择材质、形态键或骨架')
                sources = model.target_sources(clip.identity, self.kind)
                name = self.owner_name or (next(iter(sources)) if len(sources) == 1 else '')
                source = sources.get(name)
                if source is None:
                    raise ValueError('请选择此动画中已有曲线的来源')
                count, skipped = model.bind_selected_targets(
                    clip, self.kind, source, context.selected_objects, parameter=self.parameter.strip())
                details = '、'.join(f'{name}（{reason}）' for name, reason in list(skipped.items())[:4])
                if len(skipped) > 4:
                    details += f' 等 {len(skipped)} 项'
                self.report({'INFO'}, f'已绑定 {count} 条曲线' + ('。跳过 ' + details if details else ''))
            elif self.operation == 'PACKAGE':
                if clip is None or not clip.enabled:
                    raise ValueError('请选择已启用的动画')
                model._addon.add_animation_to_export_list(context, clip)
            elif self.operation=='EDIT':
                if clip is None:raise ValueError('请先选择动作')
                if self.owner_name:
                    model.focus_target(context, self.kind, self.owner_name)
                model.bind_source_actions(clip.identity, kind=self.kind, owner_name=self.owner_name)
            elif self.operation=='FIT_RANGE':
                if clip is None:raise ValueError('请先选择动作')
                model.fit_clip_range(clip)
            elif self.operation=='REMOVE':
                if clip is None:raise ValueError('请先选择动作')
                identity = clip.identity
                model.remove_group(identity)
                remove_animation_references(model, identity)
                groups=model.all_groups()
                context.scene.eiem_animation_group=groups[0].identity if groups else ''
            elif self.operation=='REMOVE_CHANNEL':
                if clip is None:raise ValueError('请先选择动作')
                identity = clip.identity
                model.remove_action_channel(identity, self.kind, self.owner_name, self.channel_name)
                if not any(group.identity == identity for group in model.all_groups()):
                    remove_animation_references(model, identity)
            return {'FINISHED'}
        except (ValueError,IndexError,AttributeError,StopIteration) as error:
            self.report({'ERROR'},str(error));return {'CANCELLED'}


def draw_clip(layout,context,model,current):
    preview = model.EFF_OT_animation_preview._saved
    layout.prop(current,'label',text='动画名称')
    row=layout.row(align=True);row.prop(current,'start');row.prop(current,'end')
    op=row.operator('eiem.animation',text='',icon='PREVIEW_RANGE')
    op.operation,op.identity='FIT_RANGE',current.identity
    row=layout.row(align=True);row.prop(current,'loop');row.prop(current,'autoplay')
    row=layout.row(align=True);row.prop(current,'speed');row.prop(current,'sample_rate')
    identity=current.identity
    op=layout.operator('eiem.animation',text='追加所选对象的 Action',icon='ADD')
    op.operation,op.identity='ADD',identity
    op=layout.operator('eiem.animation',text='绑定所选目标',icon='LINKED')
    op.operation,op.identity='BIND_TARGETS',identity
    bones=model.bone_group_members(identity)
    materials=model.material_group_members(identity)
    has_shapes=any(member.action and owner.data.shape_keys and model.shape_curves(owner,member)
                   for owner,member in model.group_members(identity))
    has_material_tracks=next(model.material_group_tracks(identity,materials),None) is not None
    game_clock_compatible=not (has_shapes or has_material_tracks)
    uses_game_bones=False
    can_preview=has_shapes or has_material_tracks
    can_edit=can_preview
    for owner,member in bones:
        tracks=model.bone_curves(owner,member) if member.action else {}
        has_face=bool(model.face_curves(owner,member)) if member.action else False
        can_preview|=bool(tracks or (has_face and (member.face_avatar_path or eiem_face_rig.has_avatar(owner))))
        can_edit|=bool(tracks or has_face)
        game_bones=model.has_game_bone_curves(owner,tracks)
        uses_game_bones|=game_bones
        if owner.type == 'ARMATURE' and (game_clock_compatible or member.game_clock or game_bones):
            label='跟随游戏动作' if len(bones)==1 else owner.name+' · 跟随游戏动作'
            layout.prop(member,'game_clock',text=label)
        if game_bones and not member.game_clock:
            layout.label(text='驱动游戏骨骼需要开启「跟随游戏动作」',icon='ERROR')
        if owner.type == 'ARMATURE':
            face_map = model.face_curves(owner, member) if member.action else {}
            if face_map:
                layout.label(text=f'{owner.name} · 游戏表情通道：{len(face_map)} 条', icon='SHAPEKEY_DATA')
            layout.prop(member, 'face_avatar_path')
        elif owner.type == 'CAMERA':
            cam_box = layout.box()
            cam_box.label(text=f'{owner.name} · 镜头轨道（script_version=3）', icon='CAMERA_DATA')
            cam_box.prop(member, 'camera_space')
            cam_box.prop(member, 'camera_height_ref')
            cam_box.prop(member, 'camera_height_scale_mode')
            if member.camera_vmd_path.strip() or member.camera_use_vmd_curve:
                cam_box.prop(member, 'camera_use_vmd_curve')
                if member.camera_use_vmd_curve:
                    cam_box.prop(member, 'camera_vmd_path')
    if bones:
        audio_owner, audio_member = bones[0]
        audio_box = layout.box()
        audio_box.label(text='配乐 / 语音轨道（script_version=3）', icon='SOUND')
        audio_box.prop(audio_member, 'audio_path', text='音频文件')
        if audio_member.audio_path.strip():
            arow = audio_box.row(align=True)
            arow.prop(audio_member, 'audio_volume')
            arow.prop(audio_member, 'audio_offset')
            arow2 = audio_box.row(align=True)
            arow2.prop(audio_member, 'audio_mute_bgm')
            arow2.prop(audio_member, 'audio_master')
    if has_material_tracks and uses_game_bones:
        layout.label(text='角色骨骼动画组目前仅支持合播骨骼、表情和形态键。',icon='INFO')
    elif has_shapes and uses_game_bones:
        layout.label(text='游戏骨骼与形态键合播请选中骨架导出。',icon='INFO')
    elif not game_clock_compatible and any(member.game_clock for _,member in bones):
        layout.label(text='合播形态键或材质，请关闭「跟随游戏动作」后导出',icon='ERROR')
    if preview or can_preview:
        row=layout.row(align=True)
        if preview:
            row.operator('eiem.animation_preview',text='停止',icon='PAUSE').stop=True
        else:
            row.operator('eiem.animation_preview',text='预览动画',icon='PLAY').identity=identity
        if can_edit:
            op=row.operator('eiem.animation',text='编辑 Action',icon='ACTION')
            op.operation,op.identity='EDIT',identity
    elif can_edit:
        op=layout.operator('eiem.animation',text='编辑 Action',icon='ACTION')
        op.operation,op.identity='EDIT',identity

    # Older projects did not persist Material Action ownership. Expose the
    # source only when it cannot be recovered without guessing.
    for material,member in materials:
        if not member.action and not member.source_bound:
            row=layout.row(align=True)
            row.label(text=material.name)
            row.prop(member,'action',text='源 Action')


class EFF_UL_animation_sources(bpy.types.UIList):
    def filter_items(self, _context, data, property_name):
        actions = getattr(data, property_name)
        preview = _animation.EFF_OT_animation_preview._saved
        name_filter = self.filter_name.casefold()
        flags = [self.bitflag_filter_item if action_has_keys(action)
                 and (not preview or action != preview['preview'])
                 and (not name_filter or name_filter in action.name.casefold()) else 0
                 for action in actions]
        return flags, bpy.types.UI_UL_list.sort_items_by_name(actions, 'name')

    def draw_item(self, _context, layout, _data, action, _icon, _active_data, _active_property):
        projection = next((obj for slot in action.slots for obj in slot.users()
                           if isinstance(obj, bpy.types.Object)
                           and obj.get('eff_effect_curve_projection')), None)
        row = layout.row(align=True)
        row.label(text=action.name, icon='PARTICLES' if projection else 'ACTION')
        if projection:
            row.label(text='随特效导出')
        else:
            op = row.operator('eiem.animation', text='加入', icon='ADD')
            op.operation, op.action_name = 'IMPORT', action.name


def action_has_keys(action):
    return any(curve.keyframe_points or curve.sampled_points
               for layer in action.layers for strip in layer.strips if hasattr(strip, 'channelbags')
               for bag in strip.channelbags for curve in bag.fcurves)


class EFF_PT_shape_animation(bpy.types.Panel):
    bl_idname = 'EFF_PT_shape_animation'
    bl_label = '动画'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'EFF'
    bl_order = -15
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        draw_animation_panel(self.layout, context, _animation)


def draw_animation_panel(layout, context, model):
    groups = model.all_groups()
    current = model.active_clip(context, groups)
    layout.label(text='已加入的动画', icon='ACTION')
    for clip in groups:
        row = layout.row(align=True)
        op = row.operator('eiem.animation', text=clip.label, icon='ACTION',
                          depress=current is not None and clip.identity == current.identity)
        op.operation, op.identity = 'SELECT', clip.identity
        row.prop(clip, 'enabled', text='导出')
    if not groups:
        layout.label(text='从下方加入要导出的 Action')
    if current:
        draw_clip(layout, context, model, current)
        draw_targets(layout, model, current)
        row = layout.row(align=True)
        if current.enabled:
            op = row.operator('eiem.animation', text='加入 Mod 包列表', icon='ADD')
            op.operation, op.identity = 'PACKAGE', current.identity
        op = row.operator('eiem.animation', text='移除动画配置', icon='REMOVE')
        op.operation, op.identity = 'REMOVE', current.identity

    layout.separator()
    draw_face_controls(layout, context)

    layout.separator()
    header, body = layout.panel('eiem_animation_sources', default_closed=False)
    header.label(text='工程 Action', icon='ACTION')
    if body:
        body.template_list('EFF_UL_animation_sources', '', bpy.data, 'actions',
                           context.scene, 'eiem_animation_source_index', rows=5)
        body.operator('eiem.animation', text='合播所选对象的 Action', icon='ADD').operation = 'ATTACH_SELECTED'
        body.operator(EFF_OT_import_vmd_dance.bl_idname, icon='POSE_HLT')
        vmd_row = body.row(align=True)
        vmd_row.operator(EFF_OT_import_vmd.bl_idname, icon='IMPORT')
        vmd_row.operator(EFF_OT_import_vmd_camera.bl_idname, icon='CAMERA_DATA')
        stage_row = body.row(align=True)
        stage_row.operator(EFF_OT_batch_retarget_vmd.bl_idname, icon='ARMATURE_DATA')
        stage_row.operator(EFF_OT_extract_overlay_action.bl_idname, icon='MOD_OFFSET')
    model._addon.draw_bone_retargets(layout, context)


def draw_face_controls(layout, context):
    rig = _face_target_armature(context)
    header, body = layout.panel('eiem_face_controls', default_closed=True)
    header.label(text='游戏表情通道（关键帧）', icon='SHAPEKEY_DATA')
    if body is None:
        return
    if rig is None:
        body.label(text='选中角色骨架即可手动添加与 K 帧游戏表情', icon='INFO')
        return
    if eiem_face_rig.has_avatar(rig):
        body.label(text='已绑定实时表情 Avatar（完整控制台见侧栏「表情控制」）', icon='CHECKMARK')
    row = body.row(align=True)
    op = row.operator('eiem.face_control', text='添加通道', icon='ADD')
    op.operation = 'ADD'
    op = row.operator('eiem.face_control', text='常用眨眼+口型', icon='PRESET')
    op.operation = 'ADD_COMMON'
    props = eiem_vmd_face.rig_face_properties(rig)
    if props:
        row = body.row(align=True)
        op = row.operator('eiem.face_control', text='全部插帧', icon='KEY_HLT')
        op.operation = 'KEYFRAME_ALL'
        op = row.operator('eiem.face_control', text='归零', icon='LOOP_BACK')
        op.operation = 'RESET_ALL'
        for name, key in props:
            item = body.row(align=True)
            item.prop(rig, f'["{key}"]', text=name, slider=True)
            op = item.operator('eiem.face_control', text='', icon='KEY_HLT')
            op.operation, op.control_name = 'KEYFRAME', name
            op = item.operator('eiem.face_control', text='', icon='X')
            op.operation, op.control_name = 'REMOVE', name
    else:
        body.label(text='添加后可拖动 0–1 滑块并插帧导出 faceTracks')


def draw_targets(layout, model, clip):
    identity = clip.identity
    header, body = layout.panel('eiem_animation_targets', default_closed=True)
    header.label(text='动画目标')
    if body is None:
        return
    for kind, icon, members in (
            ('MATERIAL', 'MATERIAL', model.material_group_members(identity)),
            ('SHAPE', 'SHAPEKEY_DATA', model.group_members(identity)),
            ('BONE', 'ARMATURE_DATA', model.bone_group_members(identity))):
        for owner, member in members:
            caption = owner.name
            if kind == 'MATERIAL':
                channel = member.property
                caption += ' · ' + channel if channel else ''
                if member.linked_source:
                    caption += ' ← ' + (member.source_material.name if member.source_material else '源材质已删除')
            else:
                channel = ''
                if member.action:
                    caption += ' · ' + member.action.name
            row = body.row(align=True)
            row.label(text=caption, icon='CAMERA_DATA' if kind == 'BONE' and owner.type == 'CAMERA' else icon)
            if kind == 'MATERIAL' and not member.linked_source and channel:
                op = row.operator('eiem.animation', text='', icon='LINKED')
                op.operation, op.identity, op.kind = 'BIND_TARGETS', identity, kind
                op.owner_name, op.parameter = owner.name, channel
            op = row.operator('eiem.animation', text='', icon='ACTION')
            op.operation, op.identity, op.kind = 'EDIT', identity, kind
            op.owner_name = (member.source_material.name if kind == 'MATERIAL'
                             and member.linked_source and member.source_material else owner.name)
            op = row.operator('eiem.animation', text='', icon='X')
            op.operation, op.identity, op.kind = 'REMOVE_CHANNEL', identity, kind
            op.owner_name, op.channel_name = owner.name, channel
            if kind == 'BONE' and owner.type == 'ARMATURE' and member.action:
                for face_name in sorted(model.face_curves(owner, member)):
                    frow = body.row(align=True)
                    frow.label(text='  表情 · ' + face_name, icon='SHAPEKEY_DATA')
                    op = frow.operator('eiem.animation', text='', icon='ACTION')
                    op.operation, op.identity, op.kind, op.owner_name = 'EDIT', identity, 'FACE', owner.name
                    op = frow.operator('eiem.animation', text='', icon='X')
                    op.operation, op.identity, op.kind = 'REMOVE_CHANNEL', identity, 'FACE'
                    op.owner_name, op.channel_name = owner.name, face_name


def register(animation):
    global _animation
    _animation=animation
    EFF_OT_import_vmd.model=animation
    EFF_OT_import_vmd_camera.model=animation
    EFF_OT_import_vmd_dance.model=animation
    EFF_OT_batch_retarget_vmd.model=animation
    EFF_OT_extract_overlay_action.model=animation
    bpy.utils.register_class(EFF_OT_import_vmd)
    bpy.utils.register_class(EFF_OT_import_vmd_camera)
    bpy.utils.register_class(EFF_OT_import_vmd_dance)
    bpy.utils.register_class(EFF_OT_batch_retarget_vmd)
    bpy.utils.register_class(EFF_OT_extract_overlay_action)
    bpy.utils.register_class(EFF_OT_face_control)
    bpy.utils.register_class(EFF_OT_animation)
    bpy.utils.register_class(EFF_UL_animation_sources)
    bpy.utils.register_class(EFF_PT_shape_animation)
    bpy.types.Scene.eiem_animation_source_index = IntProperty(options={'SKIP_SAVE'})


def unregister():
    del bpy.types.Scene.eiem_animation_source_index
    bpy.utils.unregister_class(EFF_PT_shape_animation)
    bpy.utils.unregister_class(EFF_UL_animation_sources)
    bpy.utils.unregister_class(EFF_OT_animation)
    bpy.utils.unregister_class(EFF_OT_face_control)
    bpy.utils.unregister_class(EFF_OT_extract_overlay_action)
    bpy.utils.unregister_class(EFF_OT_batch_retarget_vmd)
    bpy.utils.unregister_class(EFF_OT_import_vmd_dance)
    bpy.utils.unregister_class(EFF_OT_import_vmd_camera)
    bpy.utils.unregister_class(EFF_OT_import_vmd)
