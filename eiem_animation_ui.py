"""Action selection, preview and export settings for EFF animations."""
import bpy
from bpy.props import EnumProperty, IntProperty, StringProperty
if __package__:
    from .eiem_vmd_import import EFF_OT_import_vmd
else:
    from eiem_vmd_import import EFF_OT_import_vmd

_animation=None


class EFF_OT_animation(bpy.types.Operator):
    bl_idname='eiem.animation'
    bl_label='编辑动画'
    bl_options={'UNDO','INTERNAL'}
    operation:EnumProperty(items=(('ATTACH_SELECTED','加入所选对象的 Action','将所选对象绑定的 Action 加入一段合播动画'),
        ('ADD','加入所选对象','将所选对象当前绑定的 Action 合入当前动画'),
        ('IMPORT','加入 Action','使用已有 Action 的实际绑定对象'),
        ('SELECT','选择动画','查看这段动画的导出设置'),
        ('EDIT','编辑 Action','将源 Action 绑定到对象以编辑关键帧'),
        ('FIT_RANGE','使用关键帧范围','从动画实际绑定的曲线读取起止帧'),
        ('REMOVE','移除动作','保留源 Action 与关键帧，移除其 EFF 导出配置'),
        ('REMOVE_CHANNEL','移除通道','从当前动作移除此通道')))
    action_name:StringProperty(options={'HIDDEN'})
    switch_group:StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    identity:StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    kind:StringProperty(options={'HIDDEN'})
    owner_name:StringProperty(options={'HIDDEN'})
    channel_name:StringProperty(options={'HIDDEN'})

    def invoke(self, context, _event):
        if self.operation == 'IMPORT' and not self.action_name:
            return context.window_manager.invoke_props_dialog(self)
        return self.execute(context)

    def draw(self, _context):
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
            elif self.operation=='EDIT':
                if clip is None:raise ValueError('请先选择动作')
                model.bind_source_actions(clip.identity)
            elif self.operation=='FIT_RANGE':
                if clip is None:raise ValueError('请先选择动作')
                model.fit_clip_range(clip)
            elif self.operation=='REMOVE':
                if clip is None:raise ValueError('请先选择动作')
                identity = clip.identity
                model.remove_group(identity)
                for scene in bpy.data.scenes:
                    commands = scene.eiem_shortcut_commands
                    for index in reversed(range(len(commands))):
                        if commands[index].kind == 'ANIMATION' and commands[index].target == identity:
                            commands.remove(index)
                groups=model.all_groups()
                context.scene.eiem_animation_group=groups[0].identity if groups else ''
            elif self.operation=='REMOVE_CHANNEL':
                if clip is None:raise ValueError('请先选择动作')
                model.remove_action_channel(clip.identity,self.kind,self.owner_name,self.channel_name)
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
        can_preview|=bool(tracks or (has_face and member.face_avatar_path))
        can_edit|=bool(tracks or has_face)
        game_bones=model.has_game_bone_curves(owner,tracks)
        uses_game_bones|=game_bones
        if owner.type == 'ARMATURE' and (game_clock_compatible or member.game_clock or game_bones):
            label='跟随游戏动作' if len(bones)==1 else owner.name+' · 跟随游戏动作'
            layout.prop(member,'game_clock',text=label)
        if game_bones and not member.game_clock:
            layout.label(text='驱动游戏骨骼需要开启「跟随游戏动作」',icon='ERROR')
        if has_face:
            layout.prop(member,'face_avatar_path')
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
        op = layout.operator('eiem.animation', text='移出导出列表', icon='REMOVE')
        op.operation, op.identity = 'REMOVE', current.identity

    layout.separator()
    header, body = layout.panel('eiem_animation_sources', default_closed=False)
    header.label(text='工程 Action', icon='ACTION')
    if body:
        body.template_list('EFF_UL_animation_sources', '', bpy.data, 'actions',
                           context.scene, 'eiem_animation_source_index', rows=5)
        body.operator('eiem.animation', text='合播所选对象的 Action', icon='ADD').operation = 'ATTACH_SELECTED'
        body.operator(EFF_OT_import_vmd.bl_idname, icon='IMPORT')
    model._addon.draw_bone_retargets(layout, context)


def register(animation):
    global _animation
    _animation=animation
    EFF_OT_import_vmd.model=animation
    bpy.utils.register_class(EFF_OT_import_vmd)
    bpy.utils.register_class(EFF_OT_animation)
    bpy.utils.register_class(EFF_UL_animation_sources)
    bpy.utils.register_class(EFF_PT_shape_animation)
    bpy.types.Scene.eiem_animation_source_index = IntProperty(options={'SKIP_SAVE'})


def unregister():
    del bpy.types.Scene.eiem_animation_source_index
    bpy.utils.unregister_class(EFF_PT_shape_animation)
    bpy.utils.unregister_class(EFF_UL_animation_sources)
    bpy.utils.unregister_class(EFF_OT_animation)
    bpy.utils.unregister_class(EFF_OT_import_vmd)
