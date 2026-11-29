"""Action selection, preview and export settings for EFF animations."""
import bpy
from bpy.props import EnumProperty,StringProperty
if __package__:
    from . import eiem_material_animation
    from .eiem_vmd_import import EFF_OT_import_vmd
else:
    import eiem_material_animation
    from eiem_vmd_import import EFF_OT_import_vmd

_animation=None


class EFF_OT_animation(bpy.types.Operator):
    bl_idname='eiem.animation'
    bl_label='EFF 动画组'
    bl_options={'REGISTER','UNDO'}
    operation:EnumProperty(items=(('CREATE','新建动画组','使用所选对象当前绑定的 Action 创建独立动画组'),
        ('ADD','加入所选对象','将所选对象当前绑定的 Action 加入当前动画组'),
        ('IMPORT','加入 Action','使用已有 Action 的实际绑定对象'),
        ('EDIT','编辑 Action','将源 Action 绑定到对象以编辑关键帧'),
        ('REMOVE','移除动作','保留源 Action 与关键帧，移除其 EFF 导出配置'),
        ('REMOVE_CHANNEL','移除通道','从当前动作移除此通道')))
    action_name:StringProperty(options={'HIDDEN'})
    kind:StringProperty(options={'HIDDEN'})
    owner_name:StringProperty(options={'HIDDEN'})
    channel_name:StringProperty(options={'HIDDEN'})

    def execute(self,context):
        try:
            model=_animation
            model.stop_preview(context)
            clip=model.active_clip(context)
            if self.operation in {'CREATE','IMPORT'}:
                action=bpy.data.actions.get(self.action_name) if self.operation=='IMPORT' else None
                if self.operation=='IMPORT' and action is None:raise ValueError('Action 已删除')
                objects=model.action_source_objects(action) if action else context.selected_objects
                clip=model.create_action(objects,source_action=action,new_group=self.operation=='CREATE')
                model.set_active_group(context,clip.identity)
            elif self.operation=='ADD':
                if clip is None:raise ValueError('请先选择动作')
                count=model.add_action_channels(clip,context.selected_objects)
                if count:
                    self.report({'INFO'},'已将所选对象的 Action 加入动画组')
            elif self.operation=='EDIT':
                if clip is None:raise ValueError('请先选择动作')
                model.bind_source_actions(clip.identity)
            elif self.operation=='REMOVE':
                if clip is None:raise ValueError('请先选择动作')
                model.remove_group(clip.identity)
                groups=model.all_groups()
                context.scene.eiem_animation_group=groups[0].identity if groups else ''
            elif self.operation=='REMOVE_CHANNEL':
                if clip is None:raise ValueError('请先选择动作')
                model.remove_action_channel(clip.identity,self.kind,self.owner_name,self.channel_name)
            return {'FINISHED'}
        except (ValueError,IndexError,AttributeError,StopIteration) as error:
            self.report({'ERROR'},str(error));return {'CANCELLED'}


def draw(layout,context,model):
    groups=model.all_groups();current=model.active_clip(context,groups)
    bound={action.as_pointer() for clip in groups for action in model.source_actions(clip.identity)}
    preview=model.EFF_OT_animation_preview._saved
    raw=[action for action in bpy.data.actions
         if action.as_pointer() not in bound and (not preview or action!=preview['preview'])]
    listing=layout.box()
    listing.label(text='动画组',icon='ACTION')
    for clip in groups:
        row=listing.row(align=True)
        op=row.operator('eiem.animation_group_select',text=clip.label,icon='ACTION',
                        depress=current is not None and clip.identity==current.identity)
        op.identity=clip.identity
    if raw:listing.label(text='未分组的 Action')
    for action in raw:
        row=listing.row(align=True)
        row.label(text=action.name,icon='ACTION')
        op=row.operator('eiem.animation',text='加入',icon='ADD')
        op.operation='IMPORT';op.action_name=action.name
    if not groups and not raw:listing.label(text='尚无 Action，请先给属性插入关键帧')
    row=layout.row(align=True)
    row.operator('eiem.animation',text='从所选新建动画组',icon='ADD').operation='CREATE'
    if current:row.operator('eiem.animation',text='',icon='REMOVE').operation='REMOVE'
    if current:
        layout.operator('eiem.animation',text='将所选对象加入此组',icon='ADD').operation='ADD'
    layout.operator(EFF_OT_import_vmd.bl_idname,icon='IMPORT')
    if current is None:return

    layout.separator()
    row=layout.row(align=True);row.prop(current,'label',text='组名');row.prop(current,'enabled',text='导出')
    row=layout.row(align=True);row.prop(current,'start');row.prop(current,'end')
    row=layout.row(align=True);row.prop(current,'hotkey',text='切换按键')
    row.operator('eiem.animation_key',text='',icon='EVENT_K')
    row=layout.row(align=True);row.prop(current,'loop');row.prop(current,'autoplay')
    row=layout.row(align=True);row.prop(current,'speed');row.prop(current,'sample_rate')
    identity=current.identity
    bones=model.bone_group_members(identity)
    materials=model.material_group_members(identity)
    has_shapes=any(member.action and owner.data.shape_keys and model.shape_curves(owner,member)
                   for owner,member in model.group_members(identity))
    has_material_tracks=bones and any(
        clip.identity==identity
        for material in dict.fromkeys(material for material,_ in materials)
        for clip,_ in eiem_material_animation.action_tracks(material,strict=False))
    game_clock_compatible=not (has_shapes or has_material_tracks)
    uses_game_bones=False
    can_preview=has_shapes
    can_edit=has_shapes
    for owner,member in bones:
        tracks=model.bone_curves(owner,member) if member.action else {}
        has_face=bool(model.face_curves(owner,member)) if member.action else False
        can_preview|=bool(tracks or (has_face and member.face_avatar_path))
        can_edit|=bool(tracks or has_face)
        game_bones=model.has_game_bone_curves(owner,tracks)
        uses_game_bones|=game_bones
        if game_clock_compatible or member.game_clock or game_bones:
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
            row.operator('eiem.animation_preview',text='播放骨骼 / 形态预览',icon='PLAY')
        if can_edit:
            row.operator('eiem.animation',text='编辑 Action',icon='ACTION').operation='EDIT'
    elif can_edit:
        layout.operator('eiem.animation',text='编辑 Action',icon='ACTION').operation='EDIT'

    # Older projects did not persist Material Action ownership. Expose the
    # source only when it cannot be recovered without guessing.
    for material,member in materials:
        if not member.action and not member.source_bound:
            row=layout.row(align=True)
            row.label(text=material.name)
            row.prop(member,'action',text='源 Action')


def register(animation):
    global _animation
    _animation=animation
    EFF_OT_import_vmd.model=animation
    bpy.utils.register_class(EFF_OT_import_vmd)
    bpy.utils.register_class(EFF_OT_animation)


def unregister():
    bpy.utils.unregister_class(EFF_OT_animation)
    bpy.utils.unregister_class(EFF_OT_import_vmd)
