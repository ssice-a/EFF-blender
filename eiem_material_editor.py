"""Typed material controls over the existing, portable EFF author properties."""
import json
import math
import re
import importlib.util
from functools import lru_cache
from pathlib import Path

import bpy
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, FloatProperty,
                       FloatVectorProperty, IntProperty, StringProperty)
from bpy_extras.io_utils import ImportHelper

if __package__:
    from . import eiem_material_features as features
else:
    _feature_spec = importlib.util.spec_from_file_location(
        'EFFMaterialFeatures', Path(__file__).with_name('eiem_material_features.py'))
    features = importlib.util.module_from_spec(_feature_spec)
    _feature_spec.loader.exec_module(features)


GROUPS = (
    ('surface', '表面与颜色'), ('alpha', '透明与裁剪'), ('emission', '自发光与动态发光'),
    ('outline', '描边'), ('normal', '法线与高光'), ('vfx', '特效与溶解'),
    ('face', '脸部与表情'), ('environment', '环境效果'), ('other', '其他参数'),
    ('render', '渲染状态'),
)
MASTERS = {
    'emission': ('float._UseEmission', 'keyword._EMISSION'),
    'outline': ('float._EnableOutline',),
    'normal': (),
    'vfx': (),
    'face': (),
    'environment': (),
}
BOOLEAN_NAMES = {
    '_ZWrite', '_TransparentDepthWrite', '_AlphaClip', '_AlphaPremultiply',
    '_BackFaceNormalFlip', '_EmissionAlphaBrightBreath', '_OutlineAverageNormal',
    '_OutlineTransparent', '_ResponsiveTransparency', '_SkinRimOff',
    '_DissolveUseViewUV', '_DisableRainEffectOnMaterial', '_AvatarCustomizeEnable',
    '_ClearCoat', '_SpecRampIridescentMode', '_ParallaxUseNormal',
    '_SilkStockings', '_SilkStockingsAdvance',
}
RENDER_NAMES = {'_Cull', '_ZTest', '_ZWrite', '_SrcBlend', '_DstBlend', '_AlphaSrcBlend',
                '_AlphaDstBlend', '_MVSrcBlend', '_MVDstBlend', '_QueueOffset',
                '_characterRenderQueue', '_TransparentSortPriority', '_TransparentDepthWrite'}
_SLOT_ITEMS = {}  # Blender retains callback enum strings; keep their owners alive.
_PENDING_MATERIALS = {}
_ROW_ORDER_KEY = 'eiem_editor_rows_last'
_RAW_SEARCH_PAGE_SIZE = 24
_PARAMETER_PREFIXES = ('eiem_float.', 'eiem_int.', 'eiem_value4.', 'eiem_color.',
                       'eiem_keyword.', 'eiem_tag.')
_TEXTURE_PREFIXES = ('eiem_texture.', 'eiem_texture_scale.', 'eiem_texture_offset.')
_INFO_KEYS = ('eiem_source', 'eiem_shader', 'eiem_section')
_BLEND_TINT_KEY = 'eiem_value4._BlendTint'
_BLEND_EDITOR_STATE = 'eiem_editor_blend_hdr'


def enabled(value):
    text = str(value).strip().lower()
    if text in ('true', 'false'):
        return text == 'true'
    try:
        return float(text) != 0
    except ValueError:
        return True  # Unknown encodings must not hide their settings.


def property_kind(key, value):
    kind, _, name = key.removeprefix('eiem_').partition('.')
    if kind == 'keyword':
        return 'BOOL'
    if key == 'eiem_render_queue' or kind == 'int':
        return 'INT'
    if kind == 'float':
        if (name in BOOLEAN_NAMES or re.match(r'^_(Enable|Use)[A-Z]', name)) and str(value).lower() in ('0','1','0.0','1.0','true','false'):
            return 'BOOL'
        return 'FLOAT'
    if kind in ('color', 'value4'):
        return 'COLOR' if kind == 'color' or re.search('color|tint', name, re.I) else 'VECTOR4'
    if kind in ('texture_scale', 'texture_offset'):
        return 'VECTOR2'
    return 'TEXT'


def group_for(key):
    prop = key.removeprefix('eiem_')
    name = prop.partition('.')[2]
    lower = name.lower()
    if prop == 'render_queue' or name in RENDER_NAMES or prop.startswith('tag.'):
        return 'render'
    if 'emission' in lower or 'emissive' in lower:
        return 'emission'
    if 'alpha' in lower or 'surface' in lower or 'blendmode' in lower or 'transparen' in lower:
        return 'alpha'
    if 'outline' in lower:
        return 'outline'
    if any(x in lower for x in ('dissolve', 'vfx', 'dither', 'vat', 'cutoff', 'puppet')):
        return 'vfx'
    if any(x in lower for x in ('face', 'emotion', 'sdf', 'skinrim')):
        return 'face'
    if any(x in lower for x in ('rain', 'wet', 'wind')):
        return 'environment'
    if any(x in lower for x in ('bump', 'normal', 'metallic', 'smooth', 'rough', 'specular', 'clearcoat', 'specramp')):
        return 'normal'
    if any(x in lower for x in ('base', 'albedo', 'color', 'shadow', 'difframp')):
        return 'surface'
    return 'other'


def feature_active(material, group):
    present = [material['eiem_' + k] for k in MASTERS.get(group, ()) if 'eiem_' + k in material]
    # Unknown shaders/absent switches stay visible. Do not guess that a
    # non-emissive template texture is unused just because a keyword is off.
    return not present or any(enabled(v) for v in present)


def texture_slots(material):
    return features.texture_slots(material)


def _get(row):
    return row.id_data.get(row.key, '')


def _put(row, value):
    if row.key.startswith('eiem_float.') and features.set_uv_angle(
            row.id_data, features.property_name(row.key), value):
        return
    if row.key.startswith('eiem_float.') and features.set_uv_source(
            row.id_data, features.property_name(row.key), value):
        return
    if (row.key.startswith('eiem_float.') and property_kind(row.key, value) == 'BOOL'
            and features.profile(row.id_data)):
        features.set_switch(row.id_data, features.property_name(row.key), enabled(value))
        _prepare_material(row.id_data)
    else:
        row.id_data[row.key] = value


def _number(row, integer=False):
    if row.key == 'eiem_render_queue':
        try:
            value = int(float(_get(row)))
            if 0 <= value <= 5000:
                return value
        except (TypeError, ValueError, OverflowError):
            pass
        return features.actual_render_queue(row.id_data)
    try:
        value = float(_get(row))
        return int(value) if integer else value
    except (TypeError, ValueError, OverflowError):
        return 0 if integer else 0.0


def _vector(row, size):
    try:
        values = tuple(float(v) for v in str(_get(row)).split(','))
        return values if len(values) == size and all(math.isfinite(v) for v in values) else (0.0,) * size
    except (TypeError, ValueError):
        return (0.0,) * size


def _set_vector(row, values):
    _put(row, ','.join(format(v, '.9g') for v in values))


def _set_color(row, values):
    rgba = tuple(min(1.0, max(0.0, float(v))) for v in values)
    if row.key == _BLEND_TINT_KEY:
        _, brightness = _blend_tint_state(row.id_data)
        _write_blend_tint(row.id_data, rgba[:3], rgba[3], brightness)
    else:
        _set_vector(row, rgba)


def _get_color(row):
    if row.key == _BLEND_TINT_KEY:
        rgb, _ = _blend_tint_state(row.id_data)
        return (*rgb, min(1.0, max(0.0, _blend_tint_values(row.id_data)[3])))
    # Keep the ordinary color widget in its display range without changing
    # stored HDR values until the user explicitly edits the color.
    return tuple(min(1.0, max(0.0, value)) for value in _vector(row, 4))


def _blend_tint_values(material):
    """Read _BlendTint without routing HDR values through the 0-1 color widget."""
    try:
        values = tuple(float(value) for value in str(
            material.get(_BLEND_TINT_KEY, '1,1,1,1')).split(','))
        if len(values) != 4 or not all(math.isfinite(value) for value in values):
            raise ValueError
        return values
    except (TypeError, ValueError):
        return (1.0, 1.0, 1.0, 1.0)


def _blend_tint_state(material):
    """Decompose native HDR RGB; retained UI values are valid only for that payload."""
    native = str(material.get(_BLEND_TINT_KEY, '1,1,1,1'))
    try:
        state = json.loads(material.get(_BLEND_EDITOR_STATE, ''))
        rgb = tuple(float(value) for value in state['rgb'])
        brightness = float(state['brightness'])
        if (state['native'] == native and len(rgb) == 3
                and all(math.isfinite(value) and 0 <= value <= 1 for value in rgb)
                and math.isfinite(brightness) and brightness >= 0):
            return rgb, brightness
    except (TypeError, ValueError, KeyError, OverflowError):
        pass
    current = _blend_tint_values(material)
    brightness = max(0.0, *current[:3])
    rgb = (tuple(min(1.0, max(0.0, value / brightness)) for value in current[:3])
           if brightness > 0 else (1.0, 1.0, 1.0))
    # Reading/drawing an old material must not author a new override or UI state.
    return rgb, brightness


def _write_blend_tint(material, rgb, alpha, brightness):
    values = tuple(value * brightness for value in rgb) + (alpha,)
    material[_BLEND_TINT_KEY] = ','.join(
        format(value, '.9g') for value in values)
    # The native RGBA remains the sole exported value. Persist the decomposition
    # in the blend file so zero brightness and dark picker colors stay editable.
    material[_BLEND_EDITOR_STATE] = json.dumps(
        dict(native=material[_BLEND_TINT_KEY], rgb=rgb, brightness=brightness),
        separators=(',', ':'), allow_nan=False)


def _get_blend_brightness(material):
    return _blend_tint_state(material)[1]


def _set_blend_brightness(material, value):
    """Adjust the multiplier without changing picker RGB or native alpha."""
    target = float(value)
    if not math.isfinite(target):
        raise ValueError('HDR 亮度必须为有限数值')
    target = max(0.0, target)
    rgb, _ = _blend_tint_state(material)
    _write_blend_tint(material, rgb, _blend_tint_values(material)[3], target)


def _set_uv_speed(row, values):
    _set_vector(row, tuple(values) + _vector(row, 4)[2:])


_CHOICES = {
    '_ClearCoatNormalMode': (('VERTEX', '顶点法线', '', 0), ('TEXTURE', '法线贴图', '', 1)),
    '_Cull': (('BOTH', '双面', '', 0), ('BACK', '只显示背面', '', 1), ('FRONT', '只显示正面', '', 2)),
    '_ZTest': (('NEVER', '不通过', '', 1), ('LESS', '小于', '', 2), ('EQUAL', '等于', '', 3),
               ('LEQUAL', '小于等于', '', 4), ('GREATER', '大于', '', 5), ('NEQUAL', '不等于', '', 6),
               ('GEQUAL', '大于等于', '', 7), ('ALWAYS', '总是通过', '', 8)),
}
for _uv_fields in features.VFX_UV.values():
    _CHOICES[_uv_fields[0]] = features.UV_SET_ITEMS
def _choices(row, context):
    return _CHOICES.get(features.property_name(row.key), ())


def _set_enabled(row, value):
    features.set_feature(row.id_data, row.key, value)
    _prepare_material(row.id_data)
    if value:
        row.id_data.eiem_editor_groups[row.key].expanded = True


def _get_enabled(row):
    item = features.get_feature(row.id_data, row.key)
    return bool(item and features.active(row.id_data, item))


def _set_surface(material, value):
    features.set_surface(material, value)
    _prepare_material(material)


class EFF_PG_material_value(bpy.types.PropertyGroup):
    key: StringProperty()
    boolean: BoolProperty(get=lambda s: enabled(_get(s)), set=lambda s,v: _put(s, '1' if v else '0'))
    integer: IntProperty(get=lambda s: _number(s, True), set=lambda s,v: _put(s, str(v)))
    render_queue: IntProperty(min=0, max=5000,
                              description='对应 Unity 材质的实际 m_CustomRenderQueue',
                              get=lambda s: _number(s, True), set=lambda s,v: _put(s, str(v)))
    scalar: FloatProperty(precision=4, get=lambda s: _number(s), set=lambda s,v: _put(s, format(v, '.9g')))
    vector2: FloatVectorProperty(size=2, precision=4, get=lambda s: _vector(s, 2), set=_set_vector)
    uv_scale: FloatVectorProperty(size=2, precision=4, get=lambda s: _vector(s, 2), set=_set_vector,
                                 description='乘以对应轴的 UV 坐标。1 为原比例，2 为两倍平铺')
    uv_offset: FloatVectorProperty(size=2, precision=4, get=lambda s: _vector(s, 2), set=_set_vector,
                                  description='加到对应轴的 UV 坐标。0 为无偏移，0.25 为四分之一张贴图')
    vector4: FloatVectorProperty(size=4, precision=4, get=lambda s: _vector(s,4), set=_set_vector)
    uv_speed: FloatVectorProperty(size=2, precision=4, get=lambda s: _vector(s, 4)[:2], set=_set_uv_speed,
                                 description='游戏时间驱动的 UV 变化率。0 停止该轴的流动，负值反向')
    choice: EnumProperty(items=_choices, get=lambda s: _number(s, True), set=lambda s,v: _put(s,str(v)))
    color: FloatVectorProperty(size=4, subtype='COLOR', precision=4, min=0.0, max=1.0,
                               soft_min=0.0, soft_max=1.0,
                               get=_get_color, set=_set_color,
                               description='颜色范围为 0–1；混合图颜色与其 HDR 亮度独立，调色保留亮度倍率；其他 HDR 原值可在“原始参数”编辑')
    text: StringProperty(get=lambda s: str(_get(s)), set=_put)
class EFF_PG_material_feature(bpy.types.PropertyGroup):
    key: StringProperty()
    enabled: BoolProperty(get=_get_enabled, set=_set_enabled,
                          description='同时同步此功能的材质参数与 Shader 关键字；关闭保留贴图和数值')


class EFF_PG_material_group(bpy.types.PropertyGroup):
    name: StringProperty()
    expanded: BoolProperty(default=False, options=set())
    details_expanded: BoolProperty(default=False, options=set())


_PARAMETER_WIDGETS = (
    ('INI', '仅 INI', '只在 mod.ini 里声明参数'),
    ('NUMBER', '数值输入', '在游戏 EFF 面板输入数值'),
    ('SLIDER', '滑块', '在游戏 EFF 面板拖动滑块'),
)
_PARAMETER_CHANNELS = {
    'FLOAT': (('value', '数值', ''),),
    'COLOR': tuple((c, c.upper(), '') for c in 'rgba'),
    'VECTOR4': tuple((c, c.upper(), '') for c in 'xyzw'),
}


def _parameter_kind(material, key):
    value = material.get(key)
    if value is not None and key.startswith(('eiem_float.', 'eiem_color.', 'eiem_value4.')):
        return property_kind(key, value)
    return ''


def _parameter_value(material, key, channel):
    kind = _parameter_kind(material, key)
    channels = [item[0] for item in _PARAMETER_CHANNELS.get(kind, ())]
    try:
        values = [float(value) for value in str(material[key]).split(',')]
        if len(values) != len(channels):
            raise ValueError
        value = values[channels.index(channel)]
        if not math.isfinite(value) or abs(value) > 3.402823466e38:
            raise ValueError
        return value
    except (KeyError, ValueError) as error:
        raise ValueError(f'{material.name} 的 {features.property_name(key)} 没有有效的 {channel.upper()} 分量') from error


class EFF_PG_material_parameter(bpy.types.PropertyGroup):
    key: StringProperty()
    channel: StringProperty()
    label: StringProperty()
    widget: EnumProperty(items=_PARAMETER_WIDGETS, default='SLIDER', options=set())
    minimum: FloatProperty(precision=4, options=set())
    maximum: FloatProperty(default=1, precision=4, options=set())


def parameter_specs(material):
    targets = {'FLOAT': 'material.float', 'COLOR': 'material.color', 'VECTOR4': 'material.vector'}
    for row in material.eiem_material_parameters:
        value = _parameter_value(material, row.key, row.channel)
        yield dict(property=features.property_name(row.key), target=targets[_parameter_kind(material, row.key)],
                   channel='' if row.channel == 'value' else row.channel, default=value,
                   label=row.label, widget=row.widget, minimum=row.minimum, maximum=row.maximum)


def _parameter_channels(self, context):
    material = context_material(context, self.material_name)
    return _PARAMETER_CHANNELS.get(_parameter_kind(material, self.key), ()) if material else ()


def _search_parameter_fields(self, context, edit_text):
    material = context_material(context, self.material_name)
    if material is None:
        return []
    query = edit_text.casefold()
    return sorted(key for key in material.keys()
                  if query in key.casefold() and _parameter_kind(material, key) in _PARAMETER_CHANNELS)


def _parameter_caption(key, channel):
    name = features.property_name(key)
    return name if channel == 'value' else f'{name} {channel.upper()}'


def _load_parameter(self, context):
    material = context_material(context, self.material_name)
    if material is None or not self.channel:
        return
    saved = material.eiem_material_parameters.get(f'{self.key}:{self.channel}')
    try:
        value = _parameter_value(material, self.key, self.channel)
    except ValueError:
        value = 0
    self.default_value = self.original_value = value
    if saved is None:
        self.label = _parameter_caption(self.key, self.channel)
        self.widget = 'SLIDER'
        self.minimum, self.maximum = (0, 1) if self.channel == 'a' else (min(0, value), max(1, value))
    else:
        self.label = saved.label
        self.widget = saved.widget
        self.minimum, self.maximum = saved.minimum, saved.maximum
    self.remove = False


def _set_parameter_field(self, context):
    if not self.choose_target:
        return
    channels = _parameter_channels(self, context)
    if channels:
        self.channel = 'a' if channels is _PARAMETER_CHANNELS['COLOR'] else channels[0][0]
        _load_parameter(self, context)


def _set_parameter_material(self, context):
    if self.choose_target:
        self.key = ''


class EFF_OT_material_parameter(bpy.types.Operator):
    bl_idname = 'eiem.material_parameter'
    bl_label = '公开为参数'
    bl_description = '将此材质字段的一个分量导出为 INI 参数，可在游戏 EFF 面板调整'
    bl_options = {'UNDO'}

    choose_target: BoolProperty(options={'HIDDEN', 'SKIP_SAVE'})
    parameter_id: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    material_name: StringProperty(name='材质', update=_set_parameter_material, options={'SKIP_SAVE'})
    key: StringProperty(name='材质属性', search=_search_parameter_fields,
                        update=_set_parameter_field, options={'SKIP_SAVE'})
    channel: EnumProperty(name='分量', items=_parameter_channels, update=_load_parameter)
    label: StringProperty(name='显示名称')
    widget: EnumProperty(name='游戏面板', items=_PARAMETER_WIDGETS, default='SLIDER')
    minimum: FloatProperty(name='滑块最小值', precision=4)
    maximum: FloatProperty(name='滑块最大值', default=1, precision=4)
    default_value: FloatProperty(name='导出默认值', precision=5, options={'SKIP_SAVE'})
    original_value: FloatProperty(options={'HIDDEN', 'SKIP_SAVE'})
    remove: BoolProperty(name='移除此参数', options={'SKIP_SAVE'})

    def invoke(self, context, event):
        if self.choose_target:
            material = context_material(context)
            self.material_name = material.name if material else ''
            return context.window_manager.invoke_props_dialog(self)
        channels = _parameter_channels(self, context)
        if not channels:
            return {'CANCELLED'}
        material = context_material(context, self.material_name)
        saved = material.eiem_material_parameters.get(self.parameter_id)
        self.channel = saved.channel if saved else next(
            (item[0] for item in channels if f'{self.key}:{item[0]}' in material.eiem_material_parameters),
            'a' if channels is _PARAMETER_CHANNELS['COLOR'] else channels[0][0])
        _load_parameter(self, context)
        return context.window_manager.invoke_props_dialog(self)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        if self.choose_target:
            layout.prop_search(self, 'material_name', bpy.data, 'materials')
            layout.prop(self, 'key')
            if not _parameter_channels(self, context):
                return
        material = context_material(context, self.material_name)
        if material is None:
            return
        if self.parameter_id:
            layout.label(text=_parameter_caption(self.key, self.channel))
        elif len(_parameter_channels(self, context)) > 1:
            layout.prop(self, 'channel')
        if not self.parameter_id and not self.choose_target and f'{self.key}:{self.channel}' in material.eiem_material_parameters:
            layout.prop(self, 'remove')
        if self.remove:
            return
        try:
            _parameter_value(material, self.key, self.channel)
            layout.prop(self, 'default_value')
        except ValueError as error:
            layout.label(text=str(error), icon='ERROR')
        layout.prop(self, 'widget')
        layout.prop(self, 'label')
        if self.widget == 'SLIDER':
            layout.prop(self, 'minimum')
            layout.prop(self, 'maximum')

    def execute(self, context):
        material = context_material(context, self.material_name)
        if material is None or material.get('eff_preview_instance'):
            self.report({'ERROR'}, '请选择要编辑的材质')
            return {'CANCELLED'}
        rows = material.eiem_material_parameters
        name = f'{self.key}:{self.channel}'
        index = rows.find(name)
        if self.remove:
            index = rows.find(self.parameter_id or name)
            if index >= 0:
                rows.remove(index)
            return {'FINISHED'}
        try:
            current = _parameter_value(material, self.key, self.channel)
            if any(char in self.label for char in '\r\n'):
                raise ValueError('显示名称必须为单行文字')
            edit_value = (self.properties.is_property_set('default_value') and
                          (not self.properties.is_property_set('original_value') or
                           self.default_value != self.original_value))
            value = self.default_value if edit_value else current
            if not math.isfinite(value) or abs(value) > 3.402823466e38:
                raise ValueError('导出默认值必须是有限数值')
            if self.widget == 'SLIDER':
                if not self.minimum < self.maximum:
                    raise ValueError('滑块最大值必须大于最小值')
                if not self.minimum <= value <= self.maximum:
                    raise ValueError('导出默认值必须在滑块范围内')
        except ValueError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        if edit_value:
            channels = [item[0] for item in _parameter_channels(self, context)]
            values = str(material[self.key]).split(',')
            values[channels.index(self.channel)] = format(self.default_value, '.9g')
            _put(_row(material, self.key), ','.join(values))
        row = rows[index] if index >= 0 else rows.add()
        row.name, row.key, row.channel = name, self.key, self.channel
        row.label, row.widget = self.label.strip(), self.widget
        row.minimum, row.maximum = self.minimum, self.maximum
        return {'FINISHED'}


class EFF_PT_material_parameters(bpy.types.Panel):
    bl_label = '材质参数'
    bl_idname = 'VIEW3D_PT_eiem_material_parameters'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'EFF'
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        self.layout.operator('eiem.material_parameter', text='新增参数', icon='ADD').choose_target = True
        materials = sorted((mat for mat in bpy.data.materials
                            if mat.eiem_material_parameters and not mat.get('eff_preview_instance')),
                           key=lambda mat: mat.name.casefold())
        if not materials:
            self.layout.label(text='当前工程没有已公开的材质参数')
            return

        widget_labels = {value: label for value, label, _ in _PARAMETER_WIDGETS}
        for material in materials:
            box = self.layout.box()
            box.label(text=material.name, icon='MATERIAL')
            for row in material.eiem_material_parameters:
                caption = _parameter_caption(row.key, row.channel)
                if row.label and row.label != caption:
                    box.label(text=row.label)
                line = box.row(align=True)
                line.label(text=caption)
                if _parameter_kind(material, row.key) in _PARAMETER_CHANNELS:
                    edit = line.operator('eiem.material_parameter', text='', icon='PREFERENCES')
                    edit.material_name, edit.key, edit.parameter_id = material.name, row.key, row.name
                remove_row = line.row(align=True)
                remove_row.operator_context = 'EXEC_DEFAULT'
                remove = remove_row.operator('eiem.material_parameter', text='', icon='X')
                remove.material_name, remove.key, remove.parameter_id = material.name, row.key, row.name
                remove.remove = True
                try:
                    value = _parameter_value(material, row.key, row.channel)
                except ValueError:
                    box.label(text='源属性或分量无效', icon='ERROR')
                    continue
                widget = widget_labels[row.widget]
                if row.widget == 'SLIDER':
                    widget += f' {row.minimum:.6g}–{row.maximum:.6g}'
                box.label(text=f'默认值 {value:.9g} · {widget}')


def _row(material, key):
    rows = material.eiem_editor_values
    row = rows.get(key)
    if row is None:
        row = rows.add()
        row.name = key
    if row.key != key:
        row.key = key
    return row


@lru_cache(maxsize=128)
def _structure(material_keys, shader):
    # Cache strings/classification only, never RNA handles or parameter values.
    # External imports, undo and profile/key changes naturally change this key.
    material = dict.fromkeys(material_keys, '')
    material['eiem_shader'] = shader
    keys = [key for key in material_keys
            if key.startswith(_PARAMETER_PREFIXES + _TEXTURE_PREFIXES)
            or key == 'eiem_render_queue' or key in _INFO_KEYS]
    keys = list(dict.fromkeys(keys + ['eiem_render_queue']))
    # Empty slots already declared by the source get a UI row, without adding
    # a native texture override or any material data from Panel.draw.
    keys = list(dict.fromkeys(keys + ['eiem_texture.' + slot for slot in texture_slots(material)]))
    groups = {group_for(key) for key in keys
              if key.startswith(_PARAMETER_PREFIXES) or key == 'eiem_render_queue'}
    items = features.features(material)
    groups.update(item['key'] for item in items)
    groups.update(('surface', 'extras', 'render'))
    parameter_keys = tuple(key for key in material_keys if key.startswith(_PARAMETER_PREFIXES))
    ownership = {key: features.owner(material, key, items) for key in parameter_keys}
    by_owner = {}
    for key, owner in ownership.items():
        if owner is not None:
            by_owner.setdefault(owner, []).append(key)
    ownership['_parameter_keys'] = parameter_keys
    ownership['_keys_by_owner'] = by_owner
    ownership.update({key: features.owner(material, key, items)
                      for key in ('eiem_texture.' + slot for slot in texture_slots(material))})
    return tuple(keys), frozenset(groups), items, ownership


def _material_structure(material):
    return _structure(tuple(material.keys()), str(material.get('eiem_shader', '')))


def _schema(material):
    return _material_structure(material)[:2]


def _row_order(material):
    # When another panel first creates its saved settings, Blender appends
    # them after existing data. Include those groups so the next redraw can
    # schedule another repair, even if the EFF schema itself is unchanged.
    siblings = [prop.identifier for prop in material.bl_rna.properties
                if prop.is_runtime and prop.type in ('POINTER', 'COLLECTION')
                and prop.identifier != 'eiem_editor_values'
                and material.is_property_set(prop.identifier)]
    return '|'.join(sorted(siblings))


def _prepare_material(material):
    # RNA collections cannot be created or changed from Panel.draw. Prepare
    # all controls outside drawing, including currently collapsed sections.
    for collection in (material.eiem_editor_groups, material.eiem_editor_features):
        for index in range(len(collection) - 1, -1, -1):
            if not collection[index].name:
                collection.remove(index)
    keys, groups = _schema(material)
    items = {item['key']: item for item in features.features(material)}
    for name in items:
        if material.eiem_editor_features.get(name) is None:
            state = material.eiem_editor_features.add()
            state.name = state.key = name
    for group in sorted(groups):
        if material.eiem_editor_groups.get(group) is None:
            state = material.eiem_editor_groups.add()
            state.name = group
            item = items.get(group)
            state.expanded = features.active(material, item) if item else group in ('surface', 'alpha', 'emission', 'normal')

    order = _row_order(material)
    if material.is_editable and material.get(_ROW_ORDER_KEY) != order:
        # Blender walks the stored RNA groups in insertion order, so changing
        # registration order alone cannot repair a saved material. Move the
        # large collection after other groups without changing any row index
        # used by an Action, driver, or saved animation source path.
        saved_rows = [dict(row.items()) for row in material.eiem_editor_values]
        if saved_rows:
            material.property_unset('eiem_editor_values')
            for values in saved_rows:
                row = material.eiem_editor_values.add()
                for name, value in values.items():
                    row[name] = value
        material[_ROW_ORDER_KEY] = order

    rows = {row.name: row for row in material.eiem_editor_values}
    for key in keys:
        row = rows.get(key)
        if row is None:
            row = material.eiem_editor_values.add()
            row.name = key
        if row.key != key:
            row.key = key


def _prepare_pending():
    pending = tuple(_PENDING_MATERIALS.values())
    _PENDING_MATERIALS.clear()
    for material in pending:
        try:
            _prepare_material(material)
        except ReferenceError:
            continue  # Material was deleted before the deferred callback.
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'PROPERTIES':
                area.tag_redraw()
    return None


def _controls_ready(material):
    keys, groups, items, _ = _material_structure(material)
    rows = {row.name: row.key for row in material.eiem_editor_values}
    group_names = {row.name for row in material.eiem_editor_groups}
    feature_names = {row.name for row in material.eiem_editor_features}
    if ((not material.is_editable or material.get(_ROW_ORDER_KEY) == _row_order(material))
            and all(rows.get(key) == key for key in keys)
            and groups.issubset(group_names)
            and all(item['key'] in feature_names for item in items)):
        return True
    _PENDING_MATERIALS[material.as_pointer()] = material
    if not bpy.app.timers.is_registered(_prepare_pending):
        bpy.app.timers.register(_prepare_pending, first_interval=0.0)
    return False


def _value_layout(layout, label):
    split = layout.split(factor=0.52)
    caption = split.row()
    caption.alignment = 'LEFT'
    caption.label(text=label)
    value = split.row(align=True)
    value.use_property_split = False
    return value


def _draw_uv_pair(layout, row, field, label, first=0):
    value = _value_layout(layout, label)
    value.prop(row, field, index=first, text='U')
    value.prop(row, field, index=first + 1, text='V')
    return value


def draw_value(layout, material, key, simple=False, *, rows=None):
    row = material.eiem_editor_values.get(key) if rows is None else rows[key]
    kind = property_kind(key, material.get(key, '-1' if key == 'eiem_render_queue' else ''))
    field = {'BOOL':'boolean','INT':'integer','FLOAT':'scalar','VECTOR2':'vector2',
             'VECTOR4':'vector4','COLOR':'color','TEXT':'text'}[kind]
    if kind == 'COLOR' and material.eiem_editor_advanced and not simple:
        field = 'vector4'
    if key == 'eiem_render_queue':
        field = 'render_queue'
    name = features.property_name(key)
    if simple and name in _CHOICES:
        field = 'choice'
    elif simple and name in ('_BaseMapUVSpeed', '_EmissionMapUVSpeed',
                            *(row[1] for row in features.VFX_UV.values())):
        field = 'uv_speed'
    label = features.label(key) if simple else name or '渲染队列'
    packed_speed = simple and name == '_VFXSpecialParam' and kind == 'VECTOR4'
    if packed_speed:
        value = _draw_uv_pair(layout, row, field, 'VFX 主图流动速度')
    elif field == 'uv_speed':
        value = _draw_uv_pair(layout, row, field, label)
    else:
        value = _value_layout(layout, label)
        value.prop(row, field, text='')
    if kind in _PARAMETER_CHANNELS and key.startswith(('eiem_float.', 'eiem_color.', 'eiem_value4.')):
        active = any(item.key == key for item in material.eiem_material_parameters)
        op = value.operator('eiem.material_parameter', text='', icon='DECORATE_KEYFRAME' if active else 'DRIVER', depress=active)
        op.material_name, op.key = material.name, key
    if packed_speed:
        _draw_uv_pair(layout, row, field, 'VFX 混合图流动速度', first=2)


def _texture_transform_keys(slot):
    return tuple(prefix + slot for prefix in features.TEXTURE_TRANSFORMS)


def _draw_texture_transforms(layout, material, slot, heading=''):
    scale, offset = _texture_transform_keys(slot)
    fields = [(key, field) for key, field in ((scale, 'uv_scale'), (offset, 'uv_offset'))
              if key in material and _matches(material, key)]
    if fields and heading:
        layout.label(text=heading)
    for key, field in fields:
        label = features.TEXTURE_TRANSFORMS[key.partition('.')[0] + '.']
        _draw_uv_pair(layout, material.eiem_editor_values[key], field, label)


def _draw_texture_transforms_section(layout, material, slots):
    slots = [slot for slot in slots
             if any(key in material and _matches(material, key) for key in _texture_transform_keys(slot))]
    if not slots:
        return
    box = layout.box()
    expanded = material.eiem_editor_uv_expanded or bool(material.eiem_editor_search.strip())
    box.prop(material, 'eiem_editor_uv_expanded', text='贴图 UV 缩放与固定偏移',
             icon='TRIA_DOWN' if expanded else 'TRIA_RIGHT', emboss=False)
    if expanded:
        for slot in slots:
            _draw_texture_transforms(box, material, slot, heading=features.label('eiem_texture.' + slot))


def context_material(context, material_name=''):
    if material_name:
        return bpy.data.materials.get(material_name)
    return getattr(context, 'material', None) or getattr(getattr(context,'object',None),'active_material',None)


def empty_slot_items(self, context):
    material = context_material(context, getattr(self, 'material_name', ''))
    if not material:
        return []
    return [_SLOT_ITEMS.setdefault(name,(name, name, '为 Shader 已声明的空贴图槽添加图片')) for name in texture_slots(material)
            if not str(material.get('eiem_texture.' + name, '')).strip()]


class EFF_OT_material_texture_add(bpy.types.Operator):
    bl_idname = 'eiem.material_texture_add'
    bl_label = '添加空贴图槽'
    bl_options = {'REGISTER', 'UNDO'}
    slot: EnumProperty(name='贴图槽', items=empty_slot_items)
    material_name: StringProperty(options={'HIDDEN'})

    def invoke(self, context, event):
        if not empty_slot_items(self, context):
            self.report({'INFO'}, '没有空贴图槽')
            return {'CANCELLED'}
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        material = context_material(context, self.material_name)
        if material is None or self.slot not in texture_slots(material):
            return {'CANCELLED'}
        bpy.ops.eiem.material_texture_file('INVOKE_DEFAULT', slot=self.slot, material_name=material.name)
        return {'FINISHED'}


class EFF_OT_material_texture_file(ImportHelper, bpy.types.Operator):
    bl_idname = 'eiem.material_texture_file'
    bl_label = '选择材质贴图'
    bl_options = {'REGISTER', 'UNDO'}
    slot: StringProperty(options={'HIDDEN'})
    material_name: StringProperty(options={'HIDDEN'})
    filter_glob: StringProperty(default='*.png;*.tga;*.jpg;*.jpeg;*.tif;*.tiff;*.bmp;*.exr', options={'HIDDEN'})

    def execute(self, context):
        material = context_material(context, self.material_name)
        if material is None or self.slot not in texture_slots(material):
            self.report({'ERROR'}, 'Shader 没有声明此贴图槽')
            return {'CANCELLED'}
        material['eiem_texture.' + self.slot] = self.filepath
        return {'FINISHED'}


def _draw_raw(layout, material):
    layout.use_property_split = False
    layout.use_property_decorate = False
    query = material.eiem_editor_search.lower().strip()
    texture_box = layout.box()
    texture_box.label(text='贴图')
    slots = texture_slots(material)
    rows = {row.name: row for row in material.eiem_editor_values}
    for name in slots:
        key = 'eiem_texture.' + name
        # All assigned source/author textures remain visible even with the
        # corresponding feature off. Only never-assigned slots are compact.
        if key not in material or (not str(material[key]).strip()):
            continue
        if query and query not in name.lower():
            continue
        line = _value_layout(texture_box, name)
        line.prop(rows[key], 'text', text='')
        op = line.operator('eiem.material_texture_file', text='', icon='FILE_FOLDER'); op.slot = name; op.material_name = material.name
    texture_box.operator('eiem.material_texture_add', icon='ADD').material_name = material.name
    groups = {group:[] for group,_ in GROUPS}
    for key in material.keys():
        if key.startswith(_PARAMETER_PREFIXES):
            if not query or query in key.lower():
                groups[group_for(key)].append(key)
    if query:
        total = sum(map(len, groups.values()))
        last = max(0, (total - 1) // _RAW_SEARCH_PAGE_SIZE)
        page = min(material.eiem_editor_search_page, last)
        if last:
            nav = layout.row(align=True)
            nav.label(text=f'参数结果 {total} 项 · {page + 1}/{last + 1} 页')
            for step, icon in ((-1, 'TRIA_LEFT'), (1, 'TRIA_RIGHT')):
                button = nav.row(align=True)
                button.enabled = 0 <= page + step <= last
                op = button.operator('eiem.material_search_page', text='', icon=icon)
                op.material_name, op.page = material.name, max(0, page + step)
        start = page * _RAW_SEARCH_PAGE_SIZE
        stop = start + _RAW_SEARCH_PAGE_SIZE
        offset = 0
        for group, keys in groups.items():
            groups[group] = keys[max(0, start - offset):max(0, stop - offset)]
            offset += len(keys)
    for group, label in GROUPS:
        keys = groups[group]
        if not keys:
            continue
        state = material.eiem_editor_groups.get(group)
        box = layout.box()
        header = box.row(align=True)
        header.prop(state, 'expanded', text=label, icon='TRIA_DOWN' if state.expanded else 'TRIA_RIGHT', emboss=False)
        masters = {'eiem_' + k for k in MASTERS.get(group, ())}
        switches = [k for k in keys if k in masters]
        for key in switches:
            draw_value(box, material, key, rows=rows)
        if not (state.expanded or query):
            continue
        active = feature_active(material, group) if not material.eiem_editor_advanced else True
        if not active and not query:
            box.label(text='开启后显示详细参数')
            continue
        for key in keys:
            if key not in switches:
                draw_value(box, material, key, rows=rows)
    _draw_texture_transforms_section(layout, material, (
        name for name in slots if str(material.get('eiem_texture.' + name, '')).strip()
    ))


def _draw_info(layout, material):
    info = layout.box()
    info.prop(material, 'eiem_editor_info_expanded', text='资源信息',
              icon='TRIA_DOWN' if material.eiem_editor_info_expanded else 'TRIA_RIGHT', emboss=False)
    if material.eiem_editor_info_expanded:
        for key,label in (('eiem_source','源材质'),('eiem_shader','Shader'),('eiem_section','资源段')):
            if key in material:
                _value_layout(info, label).prop(material.eiem_editor_values.get(key), 'text', text='')


def _matches(material, key):
    query = material.eiem_editor_search.strip().casefold()
    return not query or query in key.casefold() or query in features.label(key).casefold()


def _draw_texture(layout, material, slot):
    key = 'eiem_texture.' + slot
    uv_controls = features.uv_controls(material, slot)
    if not _matches(material, key) and not any(_matches(material, control) for control in uv_controls):
        return
    row = material.eiem_editor_values[key]
    line = _value_layout(layout, features.label(key))
    line.prop(row, 'text', text='')
    op = line.operator('eiem.material_texture_file', text='', icon='FILE_FOLDER')
    op.slot = slot
    op.material_name = material.name


def _draw_textures(layout, material, slots):
    box = layout.box()
    box.label(text='贴图')
    for slot in slots:
        _draw_texture(box, material, slot)
    box.operator('eiem.material_texture_add', icon='ADD').material_name = material.name


def _draw_surface(layout, material, ownership):
    state = material.eiem_editor_groups['surface']
    box = layout.box()
    box.prop(state, 'expanded', text='表面、颜色与透明', icon='TRIA_DOWN' if state.expanded else 'TRIA_RIGHT', emboss=False)
    if not state.expanded:
        return
    if features.profile(material) == 'character':
        box.prop(material, 'eiem_editor_surface', text='表面模式')
        if features.surface_mode(material) == 1 and 'eiem_float._AlphaClipThreshold' in material:
            draw_value(box, material, 'eiem_float._AlphaClipThreshold', True)
    elif features.profile(material) == 'vfx':
        box.prop(material, 'eiem_editor_vfx_surface', text='表面混合')
    owned_keys = ownership.get('_keys_by_owner', {}).get('surface', ())
    for key in owned_keys:
        if key.startswith(_PARAMETER_PREFIXES) and ownership.get(key) == 'surface' and _matches(material, key):
            draw_value(box, material, key, True)


def _draw_feature(layout, material, item, ownership, items, profile_name):
    keys = list(ownership.get('_keys_by_owner', {}).get(item['key'], ()))
    query = material.eiem_editor_search.strip().casefold()
    slot_keys = (key for slot in item['slots'] for key in ('eiem_texture.' + slot, *_texture_transform_keys(slot)))
    if (query and query not in item['label'].casefold()
            and not any(_matches(material, key) for key in keys)
            and not any(_matches(material, key) for key in slot_keys if key in material)):
        return
    state = material.eiem_editor_groups[item['key']]
    box = layout.box()
    header = box.row(align=True)
    header.prop(state, 'expanded', text='', icon='TRIA_DOWN' if state.expanded else 'TRIA_RIGHT', emboss=False)
    if item['switch']:
        header.prop(material.eiem_editor_features[item['key']], 'enabled', text=item['label'])
    else:
        header.label(text=item['label'])
    active = features.active(material, item)
    if (not active and item['key'] != 'pbr') or not (state.expanded or query):
        return
    if item['key'] == 'pbr':
        box.label(text='P 图：R 金属、G 高光、B 阴影、A 光滑度' if active else '未使用 P 图，直接编辑表面数值')
    if item['key'] == 'vfx' and profile_name == 'character':
        box.label(text='空贴图沿用来源／Shader 默认值；选择文件后才导出覆盖')
    if item['key'] == 'breath':
        box.label(text='E 图 Alpha 控制呼吸参与度；开启时联动角色 VFX')
    if item['key'] == 'main' and profile_name == 'vfx':
        box.label(text='MainTex 默认白；TintColor 是 Shader 主色，亮度与不透明度另有参数。')
    if item['key'] == 'blend' and profile_name == 'vfx':
        box.label(text='BlendTex 默认黑；BlendTint 在 Shader 中标记 HDR / Gamma。')
        box.label(text='BlendTex UV 速度 XY 按时间、ZW 按 Custom1.Y。')
    if item['key'] == 'mask' and profile_name == 'vfx':
        box.label(text='Shader 属性说明：Mask 只影响 Alpha。')
        box.label(text='静态遮罩请将 UV 速度和旋转设为 0，并关闭遮罩扰动。')
    primary = features.PRIMARY.get(item['key'], ())
    packed_uv = set()
    if profile_name == 'vfx':
        for slot in item['slots']:
            fields = features.VFX_UV.get(slot)
            if fields:
                packed_uv.update((fields[3], features.VFX_UV_WEIGHTS[slot]))
    keys.sort(key=lambda key: primary.index(features.property_name(key)) if features.property_name(key) in primary else len(primary))
    secondary = []
    for key in keys:
        name = features.property_name(key)
        if (name == item['switch'] or key.startswith('eiem_keyword.')
                or (name == '_ClearCoatMask' and key.startswith('eiem_float.'))):
            continue
        # The selector and static-angle control write these derived GPU values.
        # Keep direct vector editing in raw/search view instead of crowding each layer.
        if name in packed_uv and not query:
            continue
        if item['key'] == 'pbr' and active and name in ('_Metallic', '_Specular', '_Smoothness'):
            continue
        if _matches(material, key):
            if name in primary or query:
                draw_value(box, material, key, True)
                if item['key'] == 'main' and profile_name == 'vfx' and name == '_UseMainTexAsAlpha':
                    box.label(text='关闭时 RGB 上色，A 控制透明度。')
                if item['key'] == 'blend' and profile_name == 'vfx' and name == '_BlendTint':
                    box.prop(material, 'eiem_blend_brightness', text='混合图亮度 (HDR)')
            else:
                secondary.append(key)
    for slot in item['slots']:
        heading = features.label('eiem_texture.' + slot) if len(item['slots']) > 1 else ''
        _draw_texture_transforms(box, material, slot, heading=heading)
    for child in items:
        if child['parent'] == item['key']:
            _draw_feature(box, material, child, ownership, items, profile_name)
    if secondary:
        box.prop(state, 'details_expanded', text='更多此功能参数',
                 icon='TRIA_DOWN' if state.details_expanded else 'TRIA_RIGHT', emboss=False)
        if state.details_expanded:
            for key in secondary:
                draw_value(box, material, key, True)


_SURFACE_STATE = {'_SurfaceType', '_EnableAlphaTest', '_BlendMode', '_AlphaPremultiply',
                  '_SrcBlend', '_DstBlend', '_AlphaSrcBlend', '_AlphaDstBlend', '_ZTest',
                  '_AlphaClipThreshold', '_AlphaClip', '_Surface', '_Blend'}


def _draw_remaining(layout, material, ownership):
    remaining = [key for key in ownership.get('_parameter_keys', ())
                 if not key.startswith(('eiem_keyword.', 'eiem_tag.'))
                 and ownership.get(key) is None and features.property_name(key) not in _SURFACE_STATE]
    state = material.eiem_editor_groups['extras']
    box = layout.box()
    box.prop(state, 'expanded', text='更多参数与渲染状态', icon='TRIA_DOWN' if state.expanded else 'TRIA_RIGHT', emboss=False)
    if state.expanded:
        for key in remaining:
            if _matches(material, key):
                draw_value(box, material, key, True)
        for name in ('_Cull', '_ZWrite', '_ZTest', '_TransparentDepthWrite'):
            key = 'eiem_float.' + name
            if key in material and key not in remaining and _matches(material, key):
                draw_value(box, material, key, True)
        for key in ('eiem_tag.RenderType',):
            if key in material and key not in remaining:
                draw_value(box, material, key, True)


def _draw_render_queue(layout, material):
    if _matches(material, 'eiem_render_queue'):
        box = layout.box()
        draw_value(box, material, 'eiem_render_queue', True)


def draw(layout, material):
    layout.use_property_split = False
    layout.use_property_decorate = False
    if not _controls_ready(material):
        layout.label(text='正在初始化材质控件…')
        return
    header = layout.row(align=True)
    header.prop(material, 'eiem_editor_search', text='', icon='VIEWZOOM')
    header.prop(material, 'eiem_editor_advanced', text='原始参数', toggle=True)
    _draw_render_queue(layout, material)
    if material.eiem_editor_advanced or not features.profile(material):
        if not features.profile(material):
            layout.label(text='此 Shader 使用原始参数编辑，保留来源功能')
        _draw_raw(layout, material)
    else:
        _, _, items, ownership = _material_structure(material)
        profile_name = features.profile(material)
        slots = features.visible_texture_slots(material, items)
        _draw_textures(layout, material, slots)
        _draw_surface(layout, material, ownership)
        for item in items:
            if not item['parent']:
                _draw_feature(layout, material, item, ownership, items, profile_name)
        _draw_remaining(layout, material, ownership)
        feature_slots = {slot for item in items for slot in item['slots']}
        _draw_texture_transforms_section(layout, material, (slot for slot in slots if slot not in feature_slots))
    _draw_info(layout, material)
    if material.is_property_set('eff_effect_author') and material.eff_effect_author:
        from . import eiem_effect_material
        eiem_effect_material.draw_sources(layout,material)


class EFF_OT_material_search_page(bpy.types.Operator):
    bl_idname = 'eiem.material_search_page'
    bl_label = '切换材质搜索结果页'
    bl_options = {'INTERNAL'}
    material_name: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    page: IntProperty(min=0, options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        material = context_material(context, self.material_name)
        if material is None or not material.is_editable:
            return {'CANCELLED'}
        material.eiem_editor_search_page = self.page
        return {'FINISHED'}


def _reset_search_page(material, _context):
    material.property_unset('eiem_editor_search_page')


CLASSES = (EFF_PG_material_value, EFF_PG_material_feature, EFF_PG_material_group,
           EFF_PG_material_parameter, EFF_OT_material_parameter, EFF_PT_material_parameters,
           EFF_OT_material_texture_add, EFF_OT_material_texture_file,
           EFF_OT_material_search_page)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Material.eiem_editor_groups = CollectionProperty(type=EFF_PG_material_group)
    bpy.types.Material.eiem_editor_features = CollectionProperty(type=EFF_PG_material_feature)
    bpy.types.Material.eiem_material_parameters = CollectionProperty(type=EFF_PG_material_parameter)
    bpy.types.Material.eiem_editor_surface = EnumProperty(items=features.SURFACE_ITEMS,
        get=features.surface_mode, set=_set_surface, description='同步透明参数、Shader 关键字和实际渲染队列；保留贴图和深度写入')
    bpy.types.Material.eiem_editor_vfx_surface = EnumProperty(items=features.VFX_SURFACE_ITEMS,
        get=features.surface_mode, set=_set_surface,
        description='编辑 Shader 原生表面类型与 Alpha/Additive 混合模式；保留深度状态')
    bpy.types.Material.eiem_editor_advanced = BoolProperty(
        options=set(),
        description='查看全部原始字段；颜色在此以 RGBA 数值编辑，可保留 HDR 值')
    bpy.types.Material.eiem_editor_search = StringProperty(update=_reset_search_page)
    bpy.types.Material.eiem_editor_search_page = IntProperty(min=0, options={'HIDDEN', 'SKIP_SAVE'})
    bpy.types.Material.eiem_editor_uv_expanded = BoolProperty(options=set())
    bpy.types.Material.eiem_editor_info_expanded = BoolProperty(options=set())
    bpy.types.Material.eiem_blend_brightness = FloatProperty(
        name='混合图亮度 (HDR)', min=0.0, soft_max=8.0,
        precision=3, get=_get_blend_brightness, set=_set_blend_brightness,
        description='导出 RGB = 混合图颜色 × 此 HDR 倍率；调亮度保留颜色与 Alpha，调色保留此倍率')
    # RNA path discovery walks preceding PropertyGroup collections. This is
    # the large collection (hundreds of fields), so keep all small UI/animation
    # groups before it. Otherwise every header/clip button scans every value.
    bpy.types.Material.eiem_editor_values = CollectionProperty(type=EFF_PG_material_value)


def unregister():
    if bpy.app.timers.is_registered(_prepare_pending):
        bpy.app.timers.unregister(_prepare_pending)
    _PENDING_MATERIALS.clear()
    _structure.cache_clear()
    for name in ('eiem_blend_brightness','eiem_editor_advanced','eiem_editor_surface','eiem_editor_vfx_surface','eiem_editor_features',
                 'eiem_editor_info_expanded','eiem_editor_uv_expanded','eiem_editor_search','eiem_editor_search_page',
                 'eiem_editor_groups','eiem_editor_values','eiem_material_parameters'):
        delattr(bpy.types.Material,name)
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
