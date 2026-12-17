"""EFF Blender facial expression console UI, preset browser, INI export and baking operators."""
from __future__ import annotations

from pathlib import Path
import re

import bpy
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    EnumProperty,
    FloatProperty,
    IntProperty,
    PointerProperty,
    StringProperty,
)
from bpy_extras.io_utils import ImportHelper

if __package__:
    from . import eiem_animation, eiem_face_rig, eiem_vmd_face
else:
    import eiem_animation
    import eiem_face_rig
    import eiem_vmd_face

_MAX_VISIBLE_SLIDERS = 80
_MAX_VISIBLE_PRESETS = 25
_FACE_MESH_ITEMS_CACHE: list[tuple[str, str, str]] = []


def _find_picker_owner(picker_obj):
    if picker_obj is None:
        return None
    for obj in bpy.data.objects:
        if obj.type == 'ARMATURE' and not obj.library and obj.data and not obj.data.library:
            cfg = getattr(obj, 'eiem_face', None)
            if cfg is not None and cfg.picker_rig == picker_obj:
                return obj
    target_name = str(picker_obj.get(eiem_face_rig.PROP_PICKER_TARGET, ''))
    target = bpy.data.objects.get(target_name)
    if target is not None and target.type == 'ARMATURE' and not target.library and target.data and not target.data.library:
        return target
    return None


def _resolve_face_armature(context):
    """Find the local editable character Armature from active object, bound mesh, or linked Face Picker."""
    if context is None:
        return None
    active = getattr(context, 'active_object', None)
    if active is not None and active.type == 'ARMATURE' and active.get(eiem_face_rig.PROP_PICKER_TAG):
        return _find_picker_owner(active)
    try:
        rig = eiem_animation.target_armature(context)
        if rig and rig.type == 'ARMATURE' and not rig.library and rig.data and not rig.data.library:
            if rig.get(eiem_face_rig.PROP_PICKER_TAG):
                return _find_picker_owner(rig)
            return rig
    except ValueError:
        pass
    return None


def _on_face_setting_change(self, _context):
    rig = getattr(self, 'id_data', None)
    if rig is not None and rig.type == 'ARMATURE' and eiem_face_rig.has_avatar(rig):
        if self.live_enabled:
            eiem_face_rig.evaluate_rig(rig, force=True, allow_mirror=False)


def _poll_picker_rig(self, obj):
    return obj is not None and obj.type == 'ARMATURE' and bool(obj.get(eiem_face_rig.PROP_PICKER_TAG))


class EFF_PG_face_rig_settings(bpy.types.PropertyGroup):
    live_enabled: BoolProperty(
        name='实时驱动',
        default=True,
        description='拖动滑块、套用预设或播放时间轴时实时更新面部骨骼、修正形态键与材质参数',
        update=_on_face_setting_change,
    )
    mirror_lr: BoolProperty(
        name='左右对称',
        default=True,
        description='开启后拖动单侧 _L_ctrl / _R_ctrl 滑块或点单行插帧时自动同步另一侧',
    )
    exclude_eye_bones: BoolProperty(
        name='排除眼球骨',
        default=False,
        description='不覆写眼球/瞳孔/高光骨骼，便于在姿态模式下手动调整视线',
        update=_on_face_setting_change,
    )
    part_filter: EnumProperty(
        name='部位',
        default='COMMON',
        items=(
            ('COMMON', '常用', '常用眨眼、情绪、口型与视线通道'),
            ('EYE', '眼睛', '左右眼睑、眼球与高光通道'),
            ('BROW', '眉毛', '左右眉毛通道'),
            ('MOUTH', '嘴巴', '口型与嘴角表情通道'),
            ('SHADER', '材质', '脸部 Shader 表情参数（如 _EmotionBlend / _EmotionIndex）'),
            ('ALL', '全部', '所有有效表情通道'),
        ),
    )
    search_text: StringProperty(
        name='搜索通道',
        default='',
        options={'TEXTEDIT_UPDATE'},
    )
    nonzero_only: BoolProperty(
        name='仅非零',
        default=False,
        description='只显示当前权重非零的表情通道',
    )
    show_inactive: BoolProperty(
        name='含空通道',
        default=False,
        description='显示当前角色上无骨骼/形态键数据的占位通道',
    )
    preset_kind_filter: EnumProperty(
        name='预设类型',
        default='ALL',
        items=(
            ('ALL', '全部', '所有原生与自定义预设'),
            ('Pose', 'Pose', '静态局部/全局姿态'),
            ('Emotion', 'Emotion', '游戏常驻情绪姿态'),
            ('Anim', 'Anim', '游戏动态表情曲线动画'),
            ('CUSTOM', '自定义', '在 Blender 中保存的自定义预设'),
        ),
    )
    preset_search: StringProperty(
        name='搜索预设',
        default='',
        options={'TEXTEDIT_UPDATE'},
    )
    preset_strength: FloatProperty(
        name='预设强度',
        default=1.0,
        min=0.0,
        max=2.0,
        soft_min=0.0,
        soft_max=1.0,
        subtype='FACTOR',
    )
    preset_mode: EnumProperty(
        name='应用模式',
        default='REPLACE',
        items=(
            ('REPLACE', '覆盖', '先归零目标部位再套用预设'),
            ('ADD', '叠加', '在当前表情权重上叠加预设'),
        ),
    )
    preset_part: EnumProperty(
        name='作用部位',
        default='ALL',
        items=(
            ('ALL', '全部位', '应用预设中的所有部位'),
            ('EYE', '仅眼睛', '只应用眼睛通道'),
            ('BROW', '仅眉毛', '只应用眉毛通道'),
            ('MOUTH', '仅嘴巴', '只应用嘴巴通道'),
            ('SHADER', '仅材质', '只应用材质参数'),
        ),
    )
    picker_rig: PointerProperty(
        name='3D 表情控制板',
        type=bpy.types.Object,
        poll=_poll_picker_rig,
    )


def _filtered_controls(rig, compiled, cfg):
    needle = cfg.search_text.strip().casefold()
    pool = compiled.controls if cfg.show_inactive else compiled.active_controls
    part = cfg.part_filter
    nonzero = cfg.nonzero_only

    # Keep COMMON ordered nicely according to COMMON_CONTROLS
    if part == 'COMMON':
        rank = {name: i for i, name in enumerate(eiem_face_rig.COMMON_CONTROLS)}
        selected = [c for c in pool if c['name'] in rank or c['group'] == 'SHADER']
        selected.sort(key=lambda c: (0 if c['name'] in rank else 1, rank.get(c['name'], 9999), c['name']))
    else:
        selected = [c for c in pool if part == 'ALL' or c['group'] == part]

    out = []
    for ctrl in selected:
        cname = ctrl['name']
        if needle and needle not in cname.casefold():
            continue
        is_sh = bool(ctrl.get('shader'))
        key = eiem_face_rig.control_property_key(cname, is_shader=is_sh)
        if nonzero:
            val = float(rig.get(key, 0.0)) if key in rig else 0.0
            default = float((ctrl.get('shader_param') or {}).get('default', 0.0)) if is_sh else 0.0
            if abs(val - default) <= 1e-5:
                continue
        out.append(ctrl)
    return out


def _filtered_presets(presets, cfg):
    needle = cfg.preset_search.strip().casefold()
    kind = cfg.preset_kind_filter
    out = []
    for preset in presets:
        if kind == 'CUSTOM':
            if not preset.get('custom'):
                continue
        elif kind != 'ALL':
            if preset.get('kind', 'Pose') != kind:
                continue
        if needle and needle not in preset.get('name', '').casefold():
            continue
        out.append(preset)
    return out


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------


class EFF_OT_face_import_avatar(ImportHelper, bpy.types.Operator):
    bl_idname = 'eiem.face_import_avatar'
    bl_label = '导入表情 Avatar JSON'
    bl_description = '导入角色 SkeletalMorphAvatarDataSO JSON 或 EFFSOURCE/face/avatar.json 并启用实时表情控制'
    bl_options = {'REGISTER', 'UNDO'}

    filename_ext = '.json'
    filter_glob: StringProperty(default='*.json', options={'HIDDEN'})
    auto_load_sibling_presets: BoolProperty(
        name='同时加载同目录 presets.json',
        default=True,
    )

    def draw(self, _context):
        self.layout.prop(self, 'auto_load_sibling_presets')

    def execute(self, context):
        try:
            rig = _resolve_face_armature(context)
            if rig is None:
                raise ValueError('请先选中一个本地角色骨架或绑定到该骨架的网格')
            compiled, preset_count = eiem_face_rig.import_avatar_file(rig, self.filepath, enable_live=True)
            if self.auto_load_sibling_presets:
                sibling = Path(self.filepath).with_name('presets.json')
                if sibling.is_file():
                    preset_count += eiem_face_rig.import_presets_file(rig, sibling, replace_all=False)
            msg = (f'已绑定表情 Avatar：{compiled.name}（{len(compiled.bone_names)} 脸骨，'
                   f'{len(compiled.active_controls)} 有效通道')
            if compiled.bs_names:
                msg += f'，{len(compiled.bs_names)} 修正形态键'
            if preset_count:
                msg += f'，{preset_count} 个预设'
            msg += '）'
            self.report({'INFO'}, msg)
            return {'FINISHED'}
        except Exception as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


class EFF_OT_face_import_presets(ImportHelper, bpy.types.Operator):
    bl_idname = 'eiem.face_import_presets'
    bl_label = '导入原生表情预设 / 动画'
    bl_description = '导入 EFF presets.json 或游戏原生 Pose / Emotion / Anim JSON（支持多选）'
    bl_options = {'REGISTER', 'UNDO'}

    filename_ext = '.json'
    filter_glob: StringProperty(default='*.json', options={'HIDDEN'})
    directory: StringProperty(subtype='DIR_PATH', options={'HIDDEN'})
    files: CollectionProperty(type=bpy.types.OperatorFileListElement, options={'HIDDEN', 'SKIP_SAVE'})
    replace_existing: BoolProperty(name='替换已有预设列表', default=False)

    def draw(self, _context):
        self.layout.prop(self, 'replace_existing')

    def execute(self, context):
        try:
            rig = _resolve_face_armature(context)
            if rig is None:
                raise ValueError('请先选中一个本地角色骨架或绑定到该骨架的网格')
            paths = []
            if self.files and self.directory:
                base = Path(self.directory)
                paths = [base / item.name for item in self.files if item.name]
            elif self.filepath:
                paths = [Path(self.filepath)]
            if not paths:
                raise ValueError('请选择至少一个 JSON 文件')
            total = 0
            for idx, path in enumerate(paths):
                total += eiem_face_rig.import_presets_file(
                    rig, path, replace_all=(self.replace_existing and idx == 0)
                )
            self.report({'INFO'}, f'已导入 {total} 个表情预设/动画')
            return {'FINISHED'}
        except Exception as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


class EFF_OT_face_action(bpy.types.Operator):
    bl_idname = 'eiem.face_action'
    bl_label = '表情控制操作'
    bl_options = {'UNDO', 'INTERNAL'}

    operation: EnumProperty(items=(
        ('RESET_ALL', '全部归零', '归零所有表情通道'),
        ('RESET_PART', '当前部位归零', '只归零当前筛选部位的表情通道'),
        ('KEYFRAME_ROW', '单通道插帧', '为当前表情通道（开启对称时含对侧）插入关键帧'),
        ('ENSURE_ROW', '激活滑块', '为该表情通道添加自定义属性滑块'),
        ('KEYFRAME_VISIBLE', '当前筛选插帧', '为当前显示的通道插入关键帧'),
        ('KEYFRAME_NONZERO', '非零通道插帧', '为所有当前非零表情通道插入关键帧'),
        ('APPLY_PRESET', '应用预设', '按当前强度、模式和部位将所选预设应用到骨架'),
        ('LOAD_ANIM_PRESET', '加载动态表情曲线', '将原生 Anim 预设加载为骨架表情通道 FCurve Action'),
        ('SAVE_CUSTOM_PRESET', '存为自定义预设', '把当前非零表情权重保存为自定义预设'),
        ('DELETE_CUSTOM_PRESET', '删除自定义预设', '删除指定自定义预设'),
        ('CLEAR_AVATAR', '解绑表情 Avatar', '从骨架移除内嵌 Avatar 数据（保留已有通道与关键帧）'),
        ('REFRESH_LIVE', '刷新面部姿态', '立即按当前通道权重重新求解面部姿态'),
        ('CREATE_PICKER', '生成 3D 表情控制板', '在角色头部旁生成轻量的 3D 视口表情控制板'),
        ('REMOVE_PICKER', '移除 3D 表情控制板', '删除关联的 3D 表情控制板'),
        ('SELECT_PICKER', '选中 3D 控制板并进入姿态模式', '快速切换到 3D 表情控制板拖拽表情'),
        ('BAKE_PICKER', '烘焙控制板到表情通道', '将 3D 控制板动画烘焙为骨架原生表情关键帧'),
    ))
    control_name: StringProperty(default='', options={'SKIP_SAVE'})
    preset_name: StringProperty(default='', options={'SKIP_SAVE'})
    preset_kind: StringProperty(default='', options={'SKIP_SAVE'})
    custom_name: StringProperty(name='预设名称', default='', options={'SKIP_SAVE'})
    start_frame: IntProperty(name='起始帧', default=1, options={'SKIP_SAVE'})
    end_frame: IntProperty(name='结束帧', default=120, options={'SKIP_SAVE'})

    def invoke(self, context, _event):
        if self.operation == 'SAVE_CUSTOM_PRESET':
            if not self.custom_name:
                self.custom_name = 'CustomPose'
            return context.window_manager.invoke_props_dialog(self, title='保存当前表情为自定义预设')
        if self.operation == 'BAKE_PICKER':
            self.start_frame = context.scene.frame_start
            self.end_frame = context.scene.frame_end
            return context.window_manager.invoke_props_dialog(self, title='烘焙 3D 控制板动画')
        return self.execute(context)

    def draw(self, _context):
        if self.operation == 'SAVE_CUSTOM_PRESET':
            self.layout.prop(self, 'custom_name')
        elif self.operation == 'BAKE_PICKER':
            self.layout.prop(self, 'start_frame')
            self.layout.prop(self, 'end_frame')

    def execute(self, context):
        try:
            rig = _resolve_face_armature(context)
            if rig is None:
                raise ValueError('请先选中一个本地角色骨架或绑定到该骨架的网格')
            cfg = rig.eiem_face
            frame = context.scene.frame_current

            if self.operation == 'RESET_ALL':
                n = eiem_face_rig.reset_rig_face(rig, part_filter='ALL')
                self.report({'INFO'}, f'已归零 {n} 个表情通道')
            elif self.operation == 'RESET_PART':
                n = eiem_face_rig.reset_rig_face(rig, part_filter=cfg.part_filter)
                self.report({'INFO'}, f'已归零当前部位 {n} 个表情通道')
            elif self.operation == 'ENSURE_ROW':
                cname = self.control_name.strip()
                if not cname:
                    raise ValueError('未指定表情通道')
                compiled = eiem_face_rig.get_compiled_avatar(rig)
                meta = compiled.control_by_name.get(cname) if compiled else None
                is_sh = bool(meta.get('shader')) if meta else eiem_face_rig.is_shader_control(cname)
                eiem_face_rig.ensure_control_property(rig, cname, is_shader=is_sh)
                rig.update_tag()
                self.report({'INFO'}, '已激活表情通道滑块：' + cname)
            elif self.operation == 'KEYFRAME_ROW':
                cname = self.control_name.strip()
                if not cname:
                    raise ValueError('未指定表情通道')
                compiled = eiem_face_rig.get_compiled_avatar(rig)
                meta = compiled.control_by_name.get(cname) if compiled else None
                is_sh = bool(meta.get('shader')) if meta else eiem_face_rig.is_shader_control(cname)
                key = eiem_face_rig.ensure_control_property(rig, cname, is_shader=is_sh)
                rig.keyframe_insert(data_path=eiem_face_rig.prop_data_path(key), frame=frame, group='游戏表情')
                keyed = [cname]
                if cfg.mirror_lr and not is_sh:
                    twin = eiem_vmd_face.mirror_control(cname)
                    if twin and (compiled is None or (twin in compiled.control_by_name and compiled.control_by_name[twin].get('active'))):
                        tkey = eiem_face_rig.ensure_control_property(rig, twin, is_shader=False)
                        rig.keyframe_insert(data_path=eiem_face_rig.prop_data_path(tkey), frame=frame, group='游戏表情')
                        keyed.append(twin)
                self.report({'INFO'}, f'已在第 {frame} 帧插入关键帧：' + '、'.join(keyed))
            elif self.operation == 'KEYFRAME_VISIBLE':
                compiled = eiem_face_rig.get_compiled_avatar(rig)
                if compiled is None:
                    raise ValueError('当前骨架尚未绑定表情 Avatar')
                ctrls = _filtered_controls(rig, compiled, cfg)[:_MAX_VISIBLE_SLIDERS]
                count = 0
                for ctrl in ctrls:
                    is_sh = bool(ctrl.get('shader'))
                    key = eiem_face_rig.ensure_control_property(rig, ctrl['name'], is_shader=is_sh)
                    rig.keyframe_insert(data_path=eiem_face_rig.prop_data_path(key), frame=frame, group='游戏表情')
                    count += 1
                self.report({'INFO'}, f'已在第 {frame} 帧为 {count} 个可见通道插入关键帧')
            elif self.operation == 'KEYFRAME_NONZERO':
                compiled = eiem_face_rig.get_compiled_avatar(rig)
                count = 0
                if compiled is not None:
                    for ctrl in compiled.active_controls:
                        is_sh = bool(ctrl.get('shader'))
                        key = eiem_face_rig.control_property_key(ctrl['name'], is_shader=is_sh)
                        default = float((ctrl.get('shader_param') or {}).get('default', 0.0)) if is_sh else 0.0
                        if key in rig and abs(float(rig[key]) - default) > 1e-5:
                            rig.keyframe_insert(data_path=eiem_face_rig.prop_data_path(key), frame=frame, group='游戏表情')
                            count += 1
                else:
                    for cname, key in eiem_vmd_face.rig_face_properties(rig):
                        if abs(float(rig[key])) > 1e-5:
                            rig.keyframe_insert(data_path=eiem_vmd_face.control_path(cname), frame=frame, group='游戏表情')
                            count += 1
                if count == 0:
                    raise ValueError('当前没有非零的表情通道可插帧')
                self.report({'INFO'}, f'已在第 {frame} 帧为 {count} 个非零通道插入关键帧')
            elif self.operation in ('APPLY_PRESET', 'LOAD_ANIM_PRESET'):
                presets = eiem_face_rig.load_presets_from_rig(rig)
                preset = next(
                    (p for p in presets if p['name'] == self.preset_name
                     and (not self.preset_kind or p.get('kind') == self.preset_kind)),
                    None,
                )
                if preset is None:
                    raise ValueError('找不到预设：' + self.preset_name)
                if self.operation == 'APPLY_PRESET':
                    n = eiem_face_rig.apply_preset_to_rig(
                        rig, preset,
                        strength=cfg.preset_strength,
                        mode=cfg.preset_mode,
                        part_filter=cfg.preset_part,
                    )
                    self.report({'INFO'}, f'已应用预设 {preset["name"]}（{n} 个通道）')
                else:
                    action, created, sf, ef = eiem_face_rig.load_anim_preset_to_action(
                        rig, preset, start_frame=frame, assign=True,
                    )
                    self.report({'INFO'}, f'已加载表情动画 {action.name}（{created} 条通道，帧 {sf}–{ef}）')
            elif self.operation == 'SAVE_CUSTOM_PRESET':
                name = self.custom_name.strip()
                if not name:
                    raise ValueError('请输入自定义预设名称')
                preset = eiem_face_rig.capture_current_as_preset(rig, name)
                eiem_face_rig.merge_presets_to_rig(rig, [preset], replace_all=False)
                self.report({'INFO'}, f'已保存自定义预设：{name}（{len(preset["controls"])} 个通道）')
            elif self.operation == 'DELETE_CUSTOM_PRESET':
                presets = eiem_face_rig.load_presets_from_rig(rig)
                kept = [p for p in presets if not (p.get('custom') and p['name'] == self.preset_name)]
                if len(kept) == len(presets):
                    raise ValueError('只能删除自定义预设')
                eiem_face_rig.save_presets_to_rig(rig, kept)
                self.report({'INFO'}, f'已删除自定义预设：{self.preset_name}')
            elif self.operation == 'CLEAR_AVATAR':
                eiem_face_rig.clear_avatar_from_rig(rig)
                self.report({'INFO'}, '已从骨架解绑表情 Avatar')
            elif self.operation == 'REFRESH_LIVE':
                eiem_face_rig.evaluate_rig(rig, force=True, allow_mirror=False)
                self.report({'INFO'}, '已刷新面部姿态')
            elif self.operation == 'CREATE_PICKER':
                picker = eiem_face_rig.create_face_picker_rig(rig)
                self.report({'INFO'}, f'已生成 3D 表情控制板：{picker.name}')
            elif self.operation == 'REMOVE_PICKER':
                if eiem_face_rig.remove_face_picker_rig(rig):
                    self.report({'INFO'}, '已移除 3D 表情控制板')
                else:
                    self.report({'INFO'}, '当前没有关联的 3D 表情控制板')
            elif self.operation == 'SELECT_PICKER':
                picker = cfg.picker_rig
                if picker is None or picker.name not in bpy.data.objects:
                    raise ValueError('当前骨架没有 3D 表情控制板')
                if context.active_object and context.active_object.mode != 'OBJECT':
                    bpy.ops.object.mode_set(mode='OBJECT')
                for obj in list(context.selected_objects):
                    obj.select_set(False)
                picker.select_set(True)
                context.view_layer.objects.active = picker
                bpy.ops.object.mode_set(mode='POSE')
            elif self.operation == 'BAKE_PICKER':
                n = eiem_face_rig.bake_picker_to_controls(rig, self.start_frame, self.end_frame)
                self.report({'INFO'}, f'已将 3D 控制板动画烘焙为 {n} 条原生表情通道曲线')
            return {'FINISHED'}
        except Exception as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


class EFF_OT_face_export_ini(bpy.types.Operator):
    bl_idname = 'eiem.face_export_ini'
    bl_label = '导出 EFF 表情规则 INI'
    bl_description = '将当前非零表情通道生成为 EFF script_version=2 的 [Rule] 配置并复制到剪贴板'
    bl_options = {'REGISTER'}

    rule_id: StringProperty(name='规则名前缀', default='CustomFace')
    scope: EnumProperty(
        name='作用域',
        default='mod',
        items=(
            ('mod', '角色 Mod 内（scope=mod）', '写在当前角色 Mod 的 mod.ini 中'),
            ('global', '全局逻辑 Mod（scope=global）', '写在 type=logic 的全局逻辑 Mod 中'),
        ),
    )
    mode: EnumProperty(
        name='覆盖模式',
        default='override',
        items=(
            ('override', 'override（覆盖指定通道）', '只覆盖写入的通道，保留游戏其余表情'),
            ('replace', 'replace（替换整张脸）', '替换角色默认表情状态'),
            ('additive', 'additive（叠加）', '在游戏当前表情上叠加权重'),
        ),
    )
    character: StringProperty(name='角色匹配（global 可选）', default='', options={'SKIP_SAVE'})
    condition: StringProperty(name='触发条件 when（可选）', default='')
    also_create_text: BoolProperty(name='同时写入 Blender 文本块', default=True)

    def invoke(self, context, _event):
        self.character = ''
        rig = _resolve_face_armature(context)
        if rig is not None:
            av_name = str(rig.data.get(eiem_face_rig.PROP_AVATAR_NAME, ''))
            m = re.search(r'data_facemorph_avatar_([A-Za-z0-9_]+)', av_name, re.I)
            if m:
                self.character = m.group(1)
        return context.window_manager.invoke_props_dialog(self, title='导出 EFF 表情规则 INI')

    def draw(self, _context):
        layout = self.layout
        layout.prop(self, 'rule_id')
        layout.prop(self, 'scope')
        layout.prop(self, 'mode')
        if self.scope == 'global':
            layout.prop(self, 'character')
        layout.prop(self, 'condition')
        layout.prop(self, 'also_create_text')

    def execute(self, context):
        try:
            rig = _resolve_face_armature(context)
            if rig is None:
                raise ValueError('请先选中一个本地角色骨架或绑定到该骨架的网格')
            ini_text = eiem_face_rig.export_face_rule_ini(
                rig,
                rule_id=self.rule_id,
                scope=self.scope,
                mode=self.mode,
                character=self.character,
                condition=self.condition,
            )
            context.window_manager.clipboard = ini_text
            if self.also_create_text:
                tname = f'EFF_FaceRule_{self.rule_id}.ini'
                txt = bpy.data.texts.get(tname) or bpy.data.texts.new(tname)
                txt.clear()
                txt.write(ini_text)
            self.report({'INFO'}, '已生成 EFF 表情规则 INI 并复制到剪贴板')
            return {'FINISHED'}
        except Exception as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


def _face_mesh_items(self, context):
    global _FACE_MESH_ITEMS_CACHE
    if context is None or getattr(context, 'scene', None) is None:
        _FACE_MESH_ITEMS_CACHE = [('', '无绑定网格', '')]
        return _FACE_MESH_ITEMS_CACHE
    rig = _resolve_face_armature(context)
    if rig is None:
        _FACE_MESH_ITEMS_CACHE = [('', '无绑定网格', '')]
        return _FACE_MESH_ITEMS_CACHE
    meshes = [
        o for o in context.scene.objects
        if o.type == 'MESH' and o.data is not None and not o.library and not o.data.library
        and o.find_armature() == rig
    ]
    # Prefer meshes with "face" / "head" in name first
    meshes.sort(key=lambda o: (0 if any(t in o.name.lower() for t in ('face', 'head')) else 1, o.name))
    if not meshes:
        _FACE_MESH_ITEMS_CACHE = [('', '无绑定网格', '')]
        return _FACE_MESH_ITEMS_CACHE
    _FACE_MESH_ITEMS_CACHE = [(o.name, o.name, '') for o in meshes]
    return _FACE_MESH_ITEMS_CACHE


class EFF_OT_face_bake_shapekeys(bpy.types.Operator):
    bl_idname = 'eiem.face_bake_shapekeys'
    bl_label = '烘焙表情为形态键'
    bl_description = '将当前表情姿态或常用原生通道烘焙到角色脸部网格的 Shape Keys'
    bl_options = {'REGISTER', 'UNDO'}

    mesh_name: EnumProperty(name='目标网格', items=_face_mesh_items, options={'SKIP_SAVE'})
    bake_mode: EnumProperty(
        name='烘焙模式',
        default='CURRENT',
        items=(
            ('CURRENT', '当前表情 -> 单个形态键', '把当前所有滑块混合后的面部变形烘焙为 1 个形态键'),
            ('COMMON', '常用通道 -> 批量形态键', '将当前角色有效的常用眨眼/情绪/口型逐一烘焙为独立形态键'),
        ),
    )
    key_name: StringProperty(name='形态键名称', default='EFF_FacePose')
    prefix: StringProperty(name='批量名称前缀', default='')

    def invoke(self, context, _event):
        return context.window_manager.invoke_props_dialog(self, title='烘焙表情为形态键')

    def draw(self, _context):
        layout = self.layout
        layout.prop(self, 'mesh_name')
        layout.prop(self, 'bake_mode')
        if self.bake_mode == 'CURRENT':
            layout.prop(self, 'key_name')
        else:
            layout.prop(self, 'prefix')

    def execute(self, context):
        try:
            rig = _resolve_face_armature(context)
            if rig is None:
                raise ValueError('请先选中一个本地角色骨架或绑定到该骨架的网格')
            mesh_obj = bpy.data.objects.get(self.mesh_name)
            if mesh_obj is None:
                raise ValueError('请选择一个绑定到该骨架的目标网格')
            if self.bake_mode == 'CURRENT':
                name = self.key_name.strip() or 'EFF_FacePose'
                block = eiem_face_rig.bake_current_pose_to_shapekey(rig, mesh_obj, name)
                self.report({'INFO'}, f'已烘焙形态键：{mesh_obj.name} -> {block.name}')
            else:
                count = eiem_face_rig.bake_controls_to_shapekeys(
                    rig, mesh_obj, list(eiem_face_rig.COMMON_CONTROLS), prefix=self.prefix
                )
                self.report({'INFO'}, f'已批量烘焙 {count} 个常用表情形态键到 {mesh_obj.name}')
            return {'FINISHED'}
        except Exception as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


class EFF_OT_face_bake_bone_action(bpy.types.Operator):
    bl_idname = 'eiem.face_bake_bone_action'
    bl_label = '烘焙表情为面部骨骼 Action'
    bl_description = '将骨架上的 EFF 表情通道关键帧烘焙为纯面部骨骼 TRS Action'
    bl_options = {'REGISTER', 'UNDO'}

    start_frame: IntProperty(name='起始帧', default=1)
    end_frame: IntProperty(name='结束帧', default=120)
    action_name: StringProperty(name='Action 名称', default='')

    def invoke(self, context, _event):
        self.start_frame = context.scene.frame_start
        self.end_frame = context.scene.frame_end
        rig = _resolve_face_armature(context)
        if rig is not None and not self.action_name:
            self.action_name = f'{rig.name}_FaceBaked'
        return context.window_manager.invoke_props_dialog(self, title='烘焙表情为面部骨骼 Action')

    def draw(self, _context):
        self.layout.prop(self, 'start_frame')
        self.layout.prop(self, 'end_frame')
        self.layout.prop(self, 'action_name')

    def execute(self, context):
        try:
            rig = _resolve_face_armature(context)
            if rig is None:
                raise ValueError('请先选中一个本地角色骨架或绑定到该骨架的网格')
            action, bones = eiem_face_rig.bake_face_curves_to_bone_action(
                rig, self.start_frame, self.end_frame, action_name=self.action_name,
            )
            self.report({'INFO'}, f'已烘焙面部骨骼 Action：{action.name}（{bones} 根骨骼）')
            return {'FINISHED'}
        except Exception as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}


# ---------------------------------------------------------------------------
# Dedicated EFF Sidebar Panel: 表情控制
# ---------------------------------------------------------------------------


class EFF_PT_face_controls(bpy.types.Panel):
    bl_idname = 'EFF_PT_face_controls'
    bl_label = '表情控制'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'EFF'
    bl_order = -14
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        rig = _resolve_face_armature(context)
        if rig is None:
            layout.label(text='请选中角色骨架或绑定到骨架的网格', icon='INFO')
            return

        cfg = rig.eiem_face
        compiled = eiem_face_rig.get_compiled_avatar(rig)

        # --- Top binding & status box ---
        status = layout.box()
        if compiled is None:
            status.label(text=f'{rig.name} · 尚未绑定表情 Avatar', icon='INFO')
            status.operator('eiem.face_import_avatar', text='导入角色表情 Avatar JSON', icon='IMPORT')
            return

        summary = f'{compiled.name} · {len(compiled.bone_names)} 脸骨 · {len(compiled.active_controls)} 通道'
        if compiled.bs_names:
            summary += f' · {len(compiled.bs_names)} 形态键'
        top_row = status.row(align=True)
        top_row.label(text=summary, icon='SHAPEKEY_DATA')
        op = top_row.operator('eiem.face_action', text='', icon='FILE_REFRESH')
        op.operation = 'REFRESH_LIVE'

        toggle_row = status.row(align=True)
        toggle_row.prop(cfg, 'live_enabled', toggle=True, icon='PLAY')
        toggle_row.prop(cfg, 'mirror_lr', toggle=True, icon='MOD_MIRROR')
        toggle_row.prop(cfg, 'exclude_eye_bones', toggle=True, icon='HIDE_OFF')

        io_row = status.row(align=True)
        io_row.operator('eiem.face_import_avatar', text='更换 Avatar', icon='IMPORT')
        io_row.operator('eiem.face_import_presets', text='导入原生预设/动画', icon='PRESET')
        op = io_row.operator('eiem.face_action', text='', icon='TRASH')
        op.operation = 'CLEAR_AVATAR'

        # --- Presets section ---
        presets = eiem_face_rig.load_presets_from_rig(rig)
        p_header, p_body = layout.panel('eiem_face_presets', default_closed=not bool(presets))
        p_header.label(text=f'原生与自定义预设（{len(presets)}）', icon='PRESET')
        if p_body is not None:
            bar = p_body.row(align=True)
            bar.prop(cfg, 'preset_strength', slider=True)
            bar.prop(cfg, 'preset_mode', text='')
            bar2 = p_body.row(align=True)
            bar2.prop(cfg, 'preset_part', text='')
            op = bar2.operator('eiem.face_action', text='存为预设', icon='ADD')
            op.operation = 'SAVE_CUSTOM_PRESET'

            if presets:
                f_row = p_body.row(align=True)
                f_row.prop(cfg, 'preset_kind_filter', text='')
                f_row.prop(cfg, 'preset_search', text='', icon='VIEWZOOM')
                filtered_p = _filtered_presets(presets, cfg)
                for preset in filtered_p[:_MAX_VISIBLE_PRESETS]:
                    prow = p_body.row(align=True)
                    kind = preset.get('kind', 'Pose')
                    tag = '★ ' if preset.get('custom') else f'[{kind}] '
                    op = prow.operator('eiem.face_action', text=tag + preset['name'])
                    op.operation = 'APPLY_PRESET'
                    op.preset_name = preset['name']
                    op.preset_kind = kind
                    if preset.get('curves'):
                        aop = prow.operator('eiem.face_action', text='', icon='ACTION')
                        aop.operation = 'LOAD_ANIM_PRESET'
                        aop.preset_name = preset['name']
                        aop.preset_kind = kind
                    if preset.get('custom'):
                        dop = prow.operator('eiem.face_action', text='', icon='X')
                        dop.operation = 'DELETE_CUSTOM_PRESET'
                        dop.preset_name = preset['name']
                if len(filtered_p) > _MAX_VISIBLE_PRESETS:
                    p_body.label(
                        text=f'仅展示前 {_MAX_VISIBLE_PRESETS} / {len(filtered_p)} 项，请输入关键词筛选',
                        icon='INFO',
                    )
            else:
                p_body.label(text='可点击上方「导入原生预设/动画」或将当前表情存为预设')

        # --- Part-filtered control sliders ---
        c_header, c_body = layout.panel('eiem_face_sliders', default_closed=False)
        c_header.label(text='分部位表情滑块（实时）', icon='OPTIONS')
        if c_body is not None:
            c_body.prop(cfg, 'part_filter', expand=True)
            srow = c_body.row(align=True)
            srow.prop(cfg, 'search_text', text='', icon='VIEWZOOM')
            srow.prop(cfg, 'nonzero_only', toggle=True)
            srow.prop(cfg, 'show_inactive', toggle=True)

            act_row = c_body.row(align=True)
            op = act_row.operator('eiem.face_action', text='非零插帧', icon='KEY_HLT')
            op.operation = 'KEYFRAME_NONZERO'
            op = act_row.operator('eiem.face_action', text='本页插帧', icon='KEYFRAME_HLT')
            op.operation = 'KEYFRAME_VISIBLE'
            op = act_row.operator('eiem.face_action', text='本页归零', icon='LOOP_BACK')
            op.operation = 'RESET_PART'
            op = act_row.operator('eiem.face_action', text='全部归零', icon='X')
            op.operation = 'RESET_ALL'

            controls = _filtered_controls(rig, compiled, cfg)
            shown = controls[:_MAX_VISIBLE_SLIDERS]
            if not shown:
                c_body.label(text='没有匹配的表情通道', icon='INFO')
            for ctrl in shown:
                cname = ctrl['name']
                is_sh = bool(ctrl.get('shader'))
                key = eiem_face_rig.control_property_key(cname, is_shader=is_sh)
                if key not in rig:
                    # Lazy ensure without mutating during draw: show add button if missing
                    row = c_body.row(align=True)
                    row.label(text=cname + ('（空）' if not ctrl.get('active') else ''))
                    op = row.operator('eiem.face_action', text='激活', icon='ADD')
                    op.operation = 'ENSURE_ROW'
                    op.control_name = cname
                    continue
                row = c_body.row(align=True)
                label = (ctrl.get('shader_param') or {}).get('name', cname) if is_sh else cname
                if not ctrl.get('active'):
                    label += '（空）'
                row.prop(rig, eiem_face_rig.prop_data_path(key), text=label, slider=True)
                kop = row.operator('eiem.face_action', text='', icon='KEY_HLT')
                kop.operation = 'KEYFRAME_ROW'
                kop.control_name = cname
            if len(controls) > _MAX_VISIBLE_SLIDERS:
                c_body.label(
                    text=f'显示前 {_MAX_VISIBLE_SLIDERS} / {len(controls)} 条，请切换部位或搜索筛选',
                    icon='INFO',
                )

        # --- 3D Picker & Export / Bake tools ---
        t_header, t_body = layout.panel('eiem_face_tools', default_closed=True)
        t_header.label(text='3D 表情控制板 / 烘焙与导出', icon='TOOL_SETTINGS')
        if t_body is not None:
            prow = t_body.row(align=True)
            if cfg.picker_rig is None:
                op = prow.operator('eiem.face_action', text='生成 3D 表情控制板', icon='ARMATURE_DATA')
                op.operation = 'CREATE_PICKER'
            else:
                op = prow.operator('eiem.face_action', text='操控 3D 控制板', icon='POSE_HLT')
                op.operation = 'SELECT_PICKER'
                op = prow.operator('eiem.face_action', text='烘焙曲线', icon='KEY_HLT')
                op.operation = 'BAKE_PICKER'
                op = prow.operator('eiem.face_action', text='', icon='TRASH')
                op.operation = 'REMOVE_PICKER'

            t_body.separator()
            t_body.operator('eiem.face_export_ini', text='导出 EFF [Rule] INI 规则', icon='COPYDOWN')
            brow = t_body.row(align=True)
            brow.operator('eiem.face_bake_shapekeys', text='烘焙为形态键', icon='SHAPEKEY_DATA')
            brow.operator('eiem.face_bake_bone_action', text='烘焙为骨骼 Action', icon='ACTION')


_CLASSES = (
    EFF_PG_face_rig_settings,
    EFF_OT_face_import_avatar,
    EFF_OT_face_import_presets,
    EFF_OT_face_action,
    EFF_OT_face_export_ini,
    EFF_OT_face_bake_shapekeys,
    EFF_OT_face_bake_bone_action,
    EFF_PT_face_controls,
)


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Object.eiem_face = PointerProperty(type=EFF_PG_face_rig_settings)
    eiem_face_rig.register_handlers()


def unregister():
    global _FACE_MESH_ITEMS_CACHE
    _FACE_MESH_ITEMS_CACHE = []
    eiem_face_rig.unregister_handlers()
    if hasattr(bpy.types.Object, 'eiem_face'):
        del bpy.types.Object.eiem_face
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
