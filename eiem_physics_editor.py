"""One sidebar editor; RNA controls project the existing serialized fields.

This module does not build game physics or maintain a second solver model.
Legacy compact author values remain import/export adapters for old projects.
"""
import copy
import json
import math
from pathlib import Path

import bpy
from bpy_extras.io_utils import ExportHelper, ImportHelper
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, FloatProperty, FloatVectorProperty,
                       IntProperty, PointerProperty, StringProperty)
from mathutils import Vector

AUTHOR = None
NATIVE = None
GROUPS = {"GROUP", "NATIVE_GROUP"}
COLLIDERS = {"COLLIDER", "NATIVE_COLLIDER"}
_ENUM_ITEM_CACHE = {}
_PRESET_ENUM_ITEM_CACHE = []
PRESET_FORMAT = "EFF_PHYSICS_PRESET/1"
PRESET_DIRECTORY = Path(__file__).with_name("physics_presets")

# Each field belongs to exactly one section. Curves stay next to their base.
SECTIONS = (
    ("ADVANCED", "代理简化", (
        ("reductionSetting.shapeDistance", "沿布面简化距离", "FLOAT"),
        ("reductionSetting.simpleDistance", "近点合并距离", "FLOAT"))),
    ("DYNAMICS", "运动范围", (
        ("motionConstraint.useMaxDistance", "限制离动画姿态的距离", "BOOL"),
        ("motionConstraint.maxDistance", "最大偏移（游戏单位）", "CURVE"),
        ("motionConstraint.useBackstop", "启用法线背面限制", "BOOL"),
        ("motionConstraint.backstopRadius", "背面限制半径", "FLOAT"),
        ("motionConstraint.backstopDistance", "背面限制距离", "CURVE"),
        ("motionConstraint.stiffness", "运动约束强度", "FLOAT"))),
    ("DYNAMICS", "根部弹簧", (
        ("springConstraint.useSpring", "启用弹簧", "BOOL"),
        ("springConstraint.springPower", "弹簧强度", "FLOAT"),
        ("springConstraint.limitDistance", "弹簧限制距离", "FLOAT"),
        ("springConstraint.normalLimitRatio", "法线限制比例", "FLOAT"),
        ("springConstraint.springNoise", "弹簧扰动", "FLOAT"))),
    ("DYNAMICS", "基础动力", (
        ("gravity", "重力加速度", "FLOAT"),
        ("gravityDirection", "重力世界方向", "VECTOR"),
        ("gravityFalloff", "姿态重力衰减", "FLOAT"),
        ("damping", "阻尼", "CURVE"),
        ("stablizationTimeAfterReset", "重置稳定时间（秒）", "FLOAT"))),
    ("DYNAMICS", "姿态与混合", (
        ("blendWeight", "输出物理混合", "FLOAT"),
        ("animationPoseRatio", "恢复参考：初始 → 动画", "FLOAT"))),
    ("DYNAMICS", "角度恢复", (
        ("angleRestorationConstraint.useAngleRestoration", "启用角度恢复", "BOOL"),
        ("angleRestorationConstraint.stiffness", "恢复强度", "CURVE"),
        ("angleRestorationConstraint.velocityAttenuation", "恢复速度衰减", "FLOAT"),
        ("angleRestorationConstraint.gravityFalloff", "恢复姿态重力衰减", "FLOAT"))),
    ("DYNAMICS", "角度限制", (
        ("angleLimitConstraint.useAngleLimit", "启用角度限制", "BOOL"),
        ("angleLimitConstraint.limitAngle", "允许角度（°）", "CURVE"),
        ("angleLimitConstraint.stiffness", "限制强度", "FLOAT"))),
    ("DYNAMICS", "形状保持", (
        ("distanceConstraint.stiffness", "长度恢复", "CURVE"),
        ("tetherConstraint.distanceCompression", "允许向根压缩比例", "FLOAT"),
        ("triangleBendingConstraint.stiffness", "三角弯曲恢复", "FLOAT"))),
    ("DYNAMICS", "惯性", (
        ("inertiaConstraint.worldInertia", "整体移动影响", "FLOAT"),
        ("inertiaConstraint.localInertia", "动画局部影响", "FLOAT"),
        ("inertiaConstraint.movementInertiaSmoothing", "整体惯性平滑", "FLOAT"),
        ("inertiaConstraint.depthInertia", "根部局部惯性抑制", "FLOAT"),
        ("inertiaConstraint.anchorInertia", "参考物体影响", "FLOAT"),
        ("inertiaConstraint.centrifualAcceleration", "离心增强", "FLOAT"))),
    ("DYNAMICS", "速度限制", (
        ("inertiaConstraint.movementSpeedLimit", "整体移动上限（单位/秒）", "LIMIT"),
        ("inertiaConstraint.rotationSpeedLimit", "整体转速上限（°/秒）", "LIMIT"),
        ("inertiaConstraint.localMovementSpeedLimit", "局部移动上限（单位/秒）", "LIMIT"),
        ("inertiaConstraint.localRotationSpeedLimit", "局部转速上限（°/秒）", "LIMIT"),
        ("inertiaConstraint.particleSpeedLimit", "模拟点速度上限（单位/秒）", "LIMIT"))),
    ("DYNAMICS", "风", tuple(("wind." + path, label, "FLOAT") for path, label in (
        ("influence", "风影响"), ("frequency", "风频率"), ("turbulence", "扰动"),
        ("blend", "风混合"), ("synchronization", "同步"),
        ("depthWeight", "深度影响"), ("movingWind", "移动风")))),
    ("COLLISION", "身体碰撞", (
        ("colliderCollisionConstraint.mode", "检测模式", "ENUM"),
        ("radius", "模拟点／边厚度", "CURVE"),
        ("colliderCollisionConstraint.friction", "摩擦", "FLOAT"))),
    ("COLLISION", "自碰撞与组间碰撞", (
        ("selfCollisionConstraint.selfMode", "自碰撞模式", "ENUM"),
        ("selfCollisionConstraint.surfaceThickness", "自碰撞厚度", "CURVE"),
        ("selfCollisionConstraint.syncMode", "组间碰撞模式", "ENUM"),
        ("selfCollisionConstraint.clothMass", "相对质量", "FLOAT"))),
    ("COLLISION", "BoneSpring 碰撞", (
        ("colliderCollisionConstraint.limitDistance", "碰撞限制距离", "CURVE"),)),
    ("ADVANCED", "运行", (
        ("updateMode", "更新模式", "ENUM"),
        ("clothSimulateWeight", "游戏模拟权重", "FLOAT"),
        ("resetSimulationToAnimationPoseWhenWeightLow", "低权重重置", "BOOL"),
        ("resetSimulationToAnimationPoseWeightThreshold", "低权重阈值", "FLOAT"))),
    ("ADVANCED", "骨骼旋转", (
        ("rotationalInterpolation", "旋转插值", "FLOAT"),
        ("rootRotation", "固定根旋转混合", "FLOAT"))),
    ("ADVANCED", "游戏 LOD", (
        ("clothAnimatorAbilityLODThreshold", "Ability LOD 阈值", "INT"),
        ("clothAnimatorLODThreshold", "Animator LOD 阈值", "INT"),
        ("clothLodFadeTime", "LOD 淡出时间", "FLOAT"))),
    ("ADVANCED", "传送", (
        ("inertiaConstraint.teleportMode", "传送处理", "ENUM"),
        ("inertiaConstraint.teleportDistance", "单帧传送距离", "FLOAT"),
        ("inertiaConstraint.teleportRotation", "单帧传送角度（°）", "FLOAT"))),
    ("ADVANCED", "剔除", (
        ("cullingSettings.cameraCullingMode", "相机剔除模式", "ENUM"),
        ("cullingSettings.cameraCullingMethod", "Renderer 选择", "ENUM"),
        ("cullingSettings.distanceCullingLength", "距离剔除", "LIMIT"),
        ("cullingSettings.distanceCullingFadeRatio", "距离剔除淡出比例", "FLOAT"))),
)
CLOTH_TYPE_NAMES = {0: "网格布料", 1: "骨链布料", 10: "骨骼弹簧"}
MAX_DISTANCE = "motionConstraint.maxDistance"
MAX_DISTANCE_ENABLED = "motionConstraint.useMaxDistance"
MOTION_TOGGLES = {
    MAX_DISTANCE: MAX_DISTANCE_ENABLED,
    "motionConstraint.backstopRadius": "motionConstraint.useBackstop",
    "motionConstraint.backstopDistance": "motionConstraint.useBackstop",
}
ENUMS = {
    "connectionMode": ((0, "骨链"), (1, "自动布面"), (2, "闭合布面"), (3, "开放布面")),
    "colliderCollisionConstraint.mode": ((0, "关闭"), (1, "Point · 模拟点"), (2, "Edge · 连线")),
    "selfCollisionConstraint.selfMode": ((0, "关闭"), (2, "FullMesh")),
    "selfCollisionConstraint.syncMode": ((0, "关闭"), (2, "FullMesh")),
    "updateMode": ((0, "Normal"), (1, "UnityPhysics"), (2, "Unscaled"), (10, "AnimatorLinkage")),
    "inertiaConstraint.teleportMode": ((0, "关闭"), (1, "重置"), (2, "保持")),
    "cullingSettings.cameraCullingMode": ((0, "关闭"), (10, "重置"), (20, "保持"), (30, "AnimatorLinkage")),
    "cullingSettings.cameraCullingMethod": ((0, "自动 Renderer"), (10, "手动 Renderer")),
    "direction": ((0, "X"), (1, "Y"), (2, "Z")),
}
COLLIDER_FIELDS = (("size.x", "起始半径", "FLOAT"), ("size.y", "末端半径", "FLOAT"),
    ("size.z", "总长（含圆头）", "FLOAT"), ("direction", "游戏局部轴向", "ENUM"),
    ("reverseDirection", "反向", "BOOL"), ("radiusSeparation", "区分两端半径", "BOOL"),
    ("alignedOnCenter", "以中心对齐", "BOOL"))


def full_path(path):
    return path if path.startswith("center.") or path in {item[0] for item in COLLIDER_FIELDS} else "serializeData." + path


def property_name(path):
    return "p_" + path.replace(".", "_")


def read_number(obj, path):
    field = NATIVE.native_field(obj, full_path(path))
    if field is not None:
        return float(field.value) if field.floating else int(field.integer)
    if obj.eiem_physics.kind == "GROUP":
        compact = {"radius.value": "node_radius", "radius.useCurve": "radius_use_curve"}
        name = compact.get(path, path if path in AUTHOR.document.PARAMETERS else None)
        if name:
            return getattr(obj.eiem_physics, name)
    return 0


def _write_number(obj, path, value):
    AUTHOR.document.require(math.isfinite(value), "物理参数必须是有限数值")
    if NATIVE.native_field(obj, full_path(path)) is not None:
        NATIVE.set_native_number(obj, full_path(path), value)
        return
    if obj.eiem_physics.kind == "GROUP":
        name = {"radius.value": "node_radius", "radius.useCurve": "radius_use_curve"}.get(
            path, path if path in AUTHOR.document.PARAMETERS else None)
        if name:
            setattr(obj.eiem_physics, name, value)
            return
    raise ValueError("Physics: 当前组没有此参数，请先应用完整原生参数模板：" + path)


def write_number(obj, path, value):
    """A single field edit affects only that field on explicitly checked groups."""
    targets = [obj]
    if obj.eiem_physics.kind in GROUPS:
        mode = cloth_type(obj)
        selected = [item for item in objects_for(obj.eiem_physics.rig, "GROUPS")
                    if item.eiem_physics.editor_selected and cloth_type(item) == mode]
        if obj in selected:
            targets = selected
    for target in targets:
        AUTHOR.document.require(has_parameter(target, path), "批量目标缺少参数：" + path)
    old = [read_number(target, path) for target in targets]
    try:
        for target in targets:
            _write_number(target, path, value)
    except Exception:
        for target, previous in zip(targets, old):
            _write_number(target, path, previous)
        raise


def has_parameter(obj, path):
    if NATIVE.native_field(obj, full_path(path)) is not None:
        return True
    return obj.eiem_physics.kind == "GROUP" and (
        path in AUTHOR.document.PARAMETERS or path in {"radius.value", "radius.useCurve"})


def cloth_type(obj):
    if obj.eiem_physics.mesh_cloth:
        return AUTHOR.document.MESH_CLOTH
    return int(read_number(obj, "clothType")) if has_parameter(obj, "clothType") else AUTHOR.document.BONE_CLOTH


def parameter_applies(mode, path):
    if path.startswith(("colliderCollisionConstraint.limitDistance", "springConstraint.")):
        return mode == AUTHOR.document.BONE_SPRING
    if path.startswith("reductionSetting."):
        return mode == AUTHOR.document.MESH_CLOTH
    if path == "connectionMode":
        return mode == AUTHOR.document.BONE_CLOTH
    if path in {"rotationalInterpolation", "rootRotation"}:
        return mode != AUTHOR.document.MESH_CLOTH
    if mode == AUTHOR.document.BONE_SPRING:
        if path in {"gravity", "gravityDirection", "gravityFalloff", "colliderCollisionConstraint.mode"}:
            return False
        return not path.startswith(("motionConstraint.", "selfCollisionConstraint.",
                                    "triangleBendingConstraint.", "distanceConstraint.", "tetherConstraint."))
    return True


def parameter_available(obj, path, kind):
    if kind == "VECTOR":
        return all(has_parameter(obj, path + "." + axis) for axis in "xyz")
    return has_parameter(obj, path + ".value" if kind in {"CURVE", "LIMIT"} else path)


def visible_parameter_sections(obj, tab=None, search=""):
    mode = cloth_type(obj)
    has_surface = mode == AUTHOR.document.MESH_CLOTH or (
        mode == AUTHOR.document.BONE_CLOTH and read_number(obj, "connectionMode") != 0)
    for section_tab, label, fields in SECTIONS:
        if tab is not None and section_tab != tab:
            continue
        matching = tuple(item for item in fields
                         if parameter_applies(mode, item[0]) and
                         (has_surface or item[0] != "triangleBendingConstraint.stiffness") and
                         search in (item[0] + item[1]).casefold() and
                         parameter_available(obj, item[0], item[2]))
        if matching:
            yield section_tab, label, matching


def vector_get(self, path):
    basis = NATIVE.API["unity_transform_matrix_to_blender_basis"]().to_3x3()
    value = Vector([read_number(self.id_data, path + "." + axis) for axis in "xyz"])
    if path == "center":
        return basis @ value + self.id_data.location
    return basis @ value


def vector_set(self, path, value):
    basis = NATIVE.API["unity_transform_matrix_to_blender_basis"]().to_3x3()
    source_value = basis.inverted() @ Vector(value)
    if path == "center":
        obj = self.id_data
        state = obj.eiem_native_physics
        ready = state.ready
        state.ready = False
        try:
            # Fold the legacy additive offset into the one serialized center.
            obj.location = (0, 0, 0)
            for axis, component in zip("xyz", source_value):
                _write_number(obj, path + "." + axis, component)
        finally:
            state.ready = ready
        if ready:
            NATIVE.rebuild(obj)
    else:
        for axis, component in zip("xyz", source_value):
            write_number(self.id_data, path + "." + axis, component)


def author_length_get(self):
    p = self.id_data.eiem_physics
    return p.span + p.radius + (p.end_radius if p.separate_radii else p.radius)


def author_length_set(self, value):
    p = self.id_data.eiem_physics
    p.span = max(0, value - p.radius - (p.end_radius if p.separate_radii else p.radius))


def enum_items(path):
    def items(self, context):
        values = ENUMS[path]
        current = int(read_number(self.id_data, path))
        if current not in {number for number, label in values}:
            values = values + ((current, "来源值 %d（未确认）" % current),)
        # Blender keeps pointers to dynamic enum strings; retain their lifetime.
        key = (path, current)
        if key not in _ENUM_ITEM_CACHE:
            _ENUM_ITEM_CACHE[key] = [(str(number), label, label, number) for number, label in values]
        return _ENUM_ITEM_CACHE[key]
    return items


class EFF_PG_physics_editor_values(bpy.types.PropertyGroup):
    """Only get/set projections, never another saved copy of parameter values."""


class EFF_PG_physics_editor_preset(bpy.types.PropertyGroup):
    name: StringProperty(name="预设名称")
    payload: StringProperty(options={"HIDDEN"})
    source: StringProperty(options={"HIDDEN"})


def define_property(path, label, kind):
    name = property_name(path)
    if kind == "VECTOR":
        def get(self):
            return vector_get(self, path)

        def set(self, value):
            vector_set(self, path, value)
        value = FloatVectorProperty(name=label, size=3,
                                    get=get, set=set)
    else:
        cast = {"BOOL": bool, "INT": int, "ENUM": int, "FLOAT": float}[kind]
        def get(self):
            return cast(read_number(self.id_data, path))

        def set(self, value):
            write_number(self.id_data, path, value)
        args = dict(name=label, get=get, set=set)
        if path == "rootRotation":
            args["description"] = (
                "根据子链方向旋转固定根。0 为跟随动画，较大值会影响该骨骼的蒙皮和其他子骨")
        if kind == "ENUM":
            args["items"] = enum_items(path)
        prop = {"BOOL": BoolProperty, "INT": IntProperty, "ENUM": EnumProperty, "FLOAT": FloatProperty}[kind]
        value = prop(**args)
    EFF_PG_physics_editor_values.__annotations__[name] = value


EFF_PG_physics_editor_values.__annotations__ = {}
for _tab, _label, _fields in SECTIONS:
    for _path, _name, _kind in _fields:
        if _kind in {"CURVE", "LIMIT"}:
            define_property(_path + ".value", _name, "FLOAT")
            define_property(_path + (".useCurve" if _kind == "CURVE" else ".use"), "沿深度变化" if _kind == "CURVE" else "启用", "BOOL")
        else:
            define_property(_path, _name, _kind)
for _path, _name, _kind in COLLIDER_FIELDS:
    define_property(_path, _name, _kind)
define_property("connectionMode", "连接方式", "ENUM")
EFF_PG_physics_editor_values.__annotations__["collider_center"] = FloatVectorProperty(
    name="局部中心（Blender 坐标）", size=3,
    get=lambda self: vector_get(self, "center"),
    set=lambda self, value: vector_set(self, "center", value))
EFF_PG_physics_editor_values.__annotations__["collider_length"] = FloatProperty(
    name="总长（含圆头）", min=0, get=author_length_get, set=author_length_set)


def rig_of_context(context):
    active = AUTHOR.rig_of(context.object)
    if active:
        return active
    group = AUTHOR.group_of(context)
    return group.eiem_physics.rig if group else None


def role_collection(rig, category):
    if not rig:
        return None
    key = rig.get("eiem_physics_collection_id")
    root = next((collection for collection in bpy.data.collections
                 if key and collection.get("eiem_physics_collection_id") == key and
                 collection.get("eiem_collection_role") == "PHYSICS"), None)
    return next((child for child in root.children
                 if child.get("eiem_physics_category") == category), None) if root else None


def objects_for(rig, category):
    collection = role_collection(rig, category)
    return list(collection.objects) if collection else []


def active_item(context):
    rig = rig_of_context(context)
    obj = getattr(context.scene, "eiem_physics_editor_item", None)
    if obj and obj.eiem_physics.rig == rig:
        return obj
    group = AUTHOR.group_of(context)
    return group if group and group.eiem_physics.rig == rig else None


def search_updated(self, context):
    obj = active_item(context) if context else None
    query = self.eiem_physics_editor_search.casefold().strip()
    if query and obj and obj.eiem_physics.kind in GROUPS:
        matching = [tab for tab, _, _ in visible_parameter_sections(obj, search=query)]
        if matching and self.eiem_physics_editor_tab not in matching:
            self.eiem_physics_editor_tab = matching[0]


def list_index_updated(self, context):
    if context is None:
        return
    items = objects_for(rig_of_context(context), self.eiem_physics_editor_category)
    index = self.eiem_physics_editor_index
    if 0 <= index < len(items):
        item = items[index]
        if item.eiem_physics.kind in GROUPS:
            self.eiem_physics_group = item
        self.eiem_physics_editor_item = item


def parameter_targets(context, active):
    mode = cloth_type(active)
    selected = [obj for obj in objects_for(active.eiem_physics.rig, "GROUPS")
                if obj.eiem_physics.editor_selected and cloth_type(obj) == mode]
    return selected or [active]


def scalar_paths(scope, mode=None):
    return {full_path(path) for tab, label, fields in SECTIONS
            if scope == "ALL" or scope == "PRESET" and tab != "COLLISION" or tab == scope
            for path, name, kind in fields if mode is None or parameter_applies(mode, path)}


def copyable_parameter(record, scope):
    try:
        AUTHOR.document.native_parameter(record)
    except ValueError:
        return False
    path = record["path"]
    if ".m_FileID" in path or path == "serializeData.connectionMode":
        return False
    return scope == "ALL" or any(path == prefix or path.startswith(prefix + ".")
                                 for prefix in scalar_paths(scope))


def capture_parameters(obj, scope="ALL"):
    AUTHOR.document.require(obj and obj.eiem_physics.kind in GROUPS, "请选择物理组")
    if NATIVE.is_parameter_group(obj):
        NATIVE.build_curve_mappings(obj)
    fields = obj.eiem_native_physics.fields
    prefixes = scalar_paths(scope, None if scope == "ALL" else cloth_type(obj))
    if scope == "PRESET":
        prefixes.discard(full_path("rootRotation"))
    records, curves = [], {}
    for field in fields:
        path = field.label
        record = {"path": path, "floating": bool(field.floating),
                  "value": float(field.value) if field.floating else int(field.integer)}
        if not copyable_parameter(record, scope):
            continue
        if scope != "ALL" and not any(path == prefix or path.startswith(prefix + ".") for prefix in prefixes):
            continue
        if any(path.startswith(parameter + ".curve.m_Curve.")
               for parameter in NATIVE.CURVE_PARAMETER_INDEX):
            continue
        records.append(record)
    for parameter, label in NATIVE.CURVE_PARAMETERS:
        if parameter in prefixes and NATIVE.native_field(obj, parameter + ".value"):
            curves[parameter] = copy.deepcopy(NATIVE.source_curve_keys(obj, parameter)[1])
    if not fields:
        records = [{"path": full_path(path), "floating": True,
                    "value": float(getattr(obj.eiem_physics, path))}
                   for path in AUTHOR.document.PARAMETERS if full_path(path) in prefixes]
        if full_path("radius") in prefixes:
            radius = AUTHOR.author_radius_record(obj)
            records.extend(({"path": full_path("radius.value"), "floating": True, "value": radius["value"]},
                            {"path": full_path("radius.useCurve"), "floating": False, "value": int(radius["useCurve"])}))
            curves[full_path("radius")] = copy.deepcopy(radius["keys"])
    payload = {"fields": records, "curves": curves, "scope": scope}
    if scope == "PRESET":
        payload["chainType"] = cloth_type(obj)
    return payload


def make_preset_document(obj, name):
    name = str(name).strip()
    AUTHOR.document.require(bool(name), "请填写预设名称")
    return {"format": PRESET_FORMAT, "name": name,
            "description": "可复用的动力与高级模拟参数及曲线。",
            "sourceChain": obj.eiem_physics.label or obj.name,
            "payload": capture_parameters(obj, "PRESET")}


def validate_preset_document(document):
    AUTHOR.document.require(isinstance(document, dict) and document.get("format") == PRESET_FORMAT,
                            "不支持的 Physics 预设文件")
    name = str(document.get("name", "")).strip()
    payload = document.get("payload")
    AUTHOR.document.require(bool(name) and isinstance(payload, dict) and
                            set(payload) == {"fields", "curves", "scope", "chainType"} and
                            payload["scope"] == "PRESET", "Physics 预设结构无效")
    allowed = scalar_paths("PRESET")
    fields = payload["fields"]
    curves = payload["curves"]
    AUTHOR.document.require(isinstance(fields, list) and bool(fields) and isinstance(curves, dict), "Physics 预设参数无效")
    seen = set()
    for record in fields:
        AUTHOR.document.require(isinstance(record, dict) and set(record) == {"path", "floating", "value"},
                                "Physics 预设字段结构无效")
        path = record["path"]
        AUTHOR.document.require(isinstance(path, str) and
                                any(path == prefix or path.startswith(prefix + ".") for prefix in allowed) and
                                path not in seen,
                                "Physics 预设包含碰撞或不可复用字段")
        AUTHOR.document.native_parameter(record)
        seen.add(path)
    curve_paths = {full_path(path) for tab, label, section in SECTIONS if tab == "DYNAMICS"
                   for path, title, kind in section if kind == "CURVE"}
    for path, keys in curves.items():
        AUTHOR.document.require(path in curve_paths and isinstance(keys, list) and len(keys) >= 2,
                                "Physics 预设曲线无效")
        previous = -1.0
        for key in keys:
            AUTHOR.document.require(isinstance(key, dict) and math.isfinite(key["time"]) and
                                    previous < key["time"] <= 1 and key["time"] >= 0,
                                    "Physics 预设曲线深度无效")
            previous = key["time"]
            for suffix in ("value", "inSlope", "outSlope", "inWeight", "outWeight"):
                AUTHOR.document.require(math.isfinite(key[suffix]), "Physics 预设曲线数值无效")
            AUTHOR.document.require(key["weightedMode"] in (0, 1, 2, 3), "Physics 预设曲线权重模式无效")
    chain_type = payload["chainType"]
    AUTHOR.document.require(chain_type is None or type(chain_type) is int,
                            "Physics 预设模拟类型无效")
    return name, payload


def add_scene_preset(scene, name, payload, source):
    presets = scene.eiem_physics_editor_presets
    existing = next((preset for preset in presets if preset.name == name and preset.source != "BUILTIN"), None)
    if existing is None and any(preset.name == name for preset in presets):
        name += "（导入）" if source == "IMPORTED" else "（本工程）"
        existing = next((preset for preset in presets if preset.name == name and preset.source != "BUILTIN"), None)
    preset = existing or presets.add()
    preset.name = name
    preset.payload = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    preset.source = source
    set_scene_preset_index(scene, next(index for index, item in enumerate(presets) if item == preset))
    return preset


def compatible_preset(scene, index, obj):
    presets = scene.eiem_physics_editor_presets
    if not 0 <= index < len(presets):
        return False
    if obj is None:
        return True
    try:
        mode = json.loads(presets[index].payload).get("chainType")
    except (AttributeError, ValueError):
        return False
    return mode is None or mode == cloth_type(obj)


def preset_enum_items(scene, context):
    obj = active_item(context) if context and context.scene == scene else None
    _PRESET_ENUM_ITEM_CACHE[:] = [
        ("PRESET_%d" % index, preset.name,
         {"BUILTIN": "随插件提供", "IMPORTED": "从文件导入", "PROJECT": "当前工程"}.get(preset.source, ""),
         index + 1)
        for index, preset in enumerate(scene.eiem_physics_editor_presets)
        if compatible_preset(scene, index, obj)]
    _PRESET_ENUM_ITEM_CACHE.insert(0, ("NONE", "选择预设", "", 0))
    return _PRESET_ENUM_ITEM_CACHE


def preset_choice_get(scene):
    context = bpy.context
    obj = active_item(context) if context.scene == scene else None
    index = scene.eiem_physics_editor_preset_index
    return index + 1 if compatible_preset(scene, index, obj) else 0


def preset_choice_set(scene, value):
    scene.eiem_physics_editor_preset_index = value - 1


def set_scene_preset_index(scene, index):
    scene.eiem_physics_editor_preset_index = max(-1, min(index, len(scene.eiem_physics_editor_presets) - 1))


def refresh_bundled_presets(*_args):
    if not hasattr(bpy.types.Scene, "eiem_physics_editor_presets"):
        return False
    scenes = getattr(bpy.data, "scenes", None)
    if scenes is None:
        return False
    documents = []
    for path in sorted(PRESET_DIRECTORY.glob("*.json")):
        document = json.loads(path.read_text(encoding="utf-8-sig"))
        name, payload = validate_preset_document(document)
        documents.append((name, payload))
    for scene in scenes:
        for index in reversed(range(len(scene.eiem_physics_editor_presets))):
            if scene.eiem_physics_editor_presets[index].source == "BUILTIN":
                scene.eiem_physics_editor_presets.remove(index)
        for name, payload in documents:
            preset = scene.eiem_physics_editor_presets.add()
            preset.name = name
            preset.payload = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            preset.source = "BUILTIN"
        set_scene_preset_index(scene, scene.eiem_physics_editor_preset_index)
    return True


def _physics_preset_refresh_timer():
    if not hasattr(bpy.types.Scene, "eiem_physics_editor_presets"):
        return None
    if not refresh_bundled_presets():
        return 0.1
    return None


@bpy.app.handlers.persistent
def _physics_preset_load_post(_unused):
    try:
        refresh_bundled_presets()
    except Exception as error:
        print("[EFF Physics] Could not load bundled presets:", error)


def validate_plan(obj, payload):
    AUTHOR.document.require(isinstance(payload, dict) and set(payload) in (
                            {"fields", "curves", "scope"}, {"fields", "curves", "scope", "colliderRefs"},
                            {"fields", "curves", "scope", "chainType"}),
                            "物理参数剪贴板无效")
    records = payload["fields"]
    AUTHOR.document.require(isinstance(records, list) and isinstance(payload["curves"], dict), "参数剪贴板结构无效")
    permitted = scalar_paths(payload["scope"])
    AUTHOR.document.require(payload["scope"] in {"ALL", "DYNAMICS", "COLLISION", "ADVANCED", "PRESET"}, "参数复制区域无效")
    if payload["scope"] == "PRESET" and payload.get("chainType") is not None:
        AUTHOR.document.require(cloth_type(obj) == payload["chainType"],
                                "预设的模拟类型与目标组不匹配")
    wanted = set()
    for record in records:
        AUTHOR.document.native_parameter(record)
        path = record["path"]
        AUTHOR.document.require(path not in wanted and copyable_parameter(record, payload["scope"]),
                                "参数剪贴板含重复或非编辑参数")
        if path == full_path("clothType"):
            AUTHOR.document.require(record["value"] == cloth_type(obj), "不能通过参数复制更改模拟类型")
        wanted.add(path)
        field = NATIVE.native_field(obj, path)
        if field is not None:
            AUTHOR.document.require(field.floating == record["floating"], "参数类型不匹配：" + path)
        elif obj.eiem_physics.kind == "NATIVE_GROUP":
            raise ValueError("Physics: 目标组缺少参数：" + path)
    for parameter, keys in payload["curves"].items():
        AUTHOR.document.require(parameter in permitted and parameter in NATIVE.CURVE_PARAMETER_INDEX and
                                isinstance(keys, list) and len(keys) >= 2, "曲线参数无效")
        previous = -1.0
        for key in keys:
            AUTHOR.document.require(isinstance(key, dict) and math.isfinite(key["time"]) and
                                    previous < key["time"] <= 1 and key["time"] >= 0, "曲线深度必须递增且位于 0～1")
            previous = key["time"]
            for suffix in ("value", "inSlope", "outSlope", "inWeight", "outWeight"):
                AUTHOR.document.require(math.isfinite(key[suffix]), "曲线数值无效")
            AUTHOR.document.require(key["weightedMode"] in (0, 1, 2, 3), "曲线权重模式无效")
    if not obj.eiem_native_physics.fields:
        AUTHOR.document.require(payload["scope"] == "ALL" or not payload["curves"] or
                                set(payload["curves"]) == {full_path("radius")},
                                "请先将完整参数模板应用到此新建组，再粘贴局部参数")
    # Accept the earlier clipboard shape, but never apply its colliderRefs.
    # Each chain keeps the collision set explicitly assigned to it.


def apply_parameters(obj, payload):
    state = obj.eiem_native_physics
    previous_ready = bool(state.ready)
    state.ready = False
    try:
        if not len(state.fields):
            expanded = copy.deepcopy(payload["fields"])
            for parameter, keys in payload["curves"].items():
                for index, key in enumerate(keys):
                    for suffix, value in key.items():
                        expanded.append({"path": "%s.curve.m_Curve.%d.%s" % (parameter, index, suffix),
                                         "floating": suffix != "weightedMode", "value": value})
            AUTHOR.load_author_native_fields(obj, expanded)
            previous_ready = True
            state.ready = False
        for parameter, keys in payload["curves"].items():
            NATIVE.replace_curve_key_fields(obj, parameter, keys)
            NATIVE.mark_curve_mapping_edited(obj, parameter)
            node = NATIVE.curve_mapping_node(obj, parameter)
            if node:
                NATIVE.load_curve_mapping(obj, parameter, keys)
        for record in payload["fields"]:
            if NATIVE.native_field(obj, record["path"]) is None and obj.eiem_physics.kind == "GROUP":
                field = state.fields.add()
                field.label = record["path"]
                field.path = json.dumps(record["path"])
                field.original = json.dumps(record["value"])
                field.floating = record["floating"]
            NATIVE.set_native_number(obj, record["path"], record["value"])
    finally:
        state.ready = previous_ready
    if obj.eiem_physics.kind == "GROUP":
        if NATIVE.is_parameter_group(obj):
            AUTHOR.sync_author_controls_from_native_fields(obj, rebuild_preview=False)
        else:
            state.ready = False
            try:
                for name in AUTHOR.document.PARAMETERS:
                    field = NATIVE.native_field(obj, full_path(name))
                    if field is not None:
                        setattr(obj.eiem_physics, name, field.value)
            finally:
                state.ready = previous_ready
            if NATIVE.native_field(obj, full_path("radius.value")):
                AUTHOR.load_author_radius(obj, NATIVE.mapped_radius(obj))
            AUTHOR.persist_author_native_fields(obj)
    if NATIVE.is_parameter_group(obj):
        NATIVE.build_curve_mappings(obj)
    changed = {record["path"] for record in payload["fields"]} | set(payload["curves"])
    if any(path in NATIVE.ANGLE_VISUAL_FIELDS or path.startswith("serializeData.angleLimitConstraint.") or
           path.startswith("serializeData.radius") for path in changed):
        if obj.eiem_physics.kind == "GROUP":
            AUTHOR.rebuild_group(obj)
        else:
            NATIVE.schedule_group_preview(obj)


def backup_parameters(obj):
    return {"fields": [{"path": field.path, "label": field.label, "original": field.original,
                         "floating": bool(field.floating), "value": field.value,
                         "integer": field.integer} for field in obj.eiem_native_physics.fields],
            "compact": {name: getattr(obj.eiem_physics, name) for name in AUTHOR.document.PARAMETERS},
            "radius": AUTHOR.author_radius_record(obj) if obj.eiem_physics.kind == "GROUP" else None,
            "snapshot": obj.eiem_physics.native_parameter_snapshot,
            "curves": obj.get(NATIVE.CURVE_MAPPING_EDITED),
            "ready": obj.eiem_native_physics.ready}


def restore_parameters(obj, backup):
    state = obj.eiem_native_physics
    state.ready = False
    try:
        state.fields.clear()
        for record in backup["fields"]:
            field = state.fields.add()
            for key, value in record.items():
                setattr(field, key, value)
        for name, value in backup["compact"].items():
            setattr(obj.eiem_physics, name, value)
        if backup["radius"]:
            AUTHOR.load_author_radius(obj, backup["radius"])
        obj.eiem_physics.native_parameter_snapshot = backup["snapshot"]
        if backup["curves"] is None:
            if NATIVE.CURVE_MAPPING_EDITED in obj:
                del obj[NATIVE.CURVE_MAPPING_EDITED]
        else:
            obj[NATIVE.CURVE_MAPPING_EDITED] = backup["curves"]
        if NATIVE.is_parameter_group(obj):
            for parameter, label in NATIVE.CURVE_PARAMETERS:
                NATIVE.load_curve_mapping(obj, parameter, NATIVE.source_curve_keys(obj, parameter)[1])
    finally:
        state.ready = backup["ready"]


def paste_to_targets(targets, payload):
    AUTHOR.document.require(bool(targets), "没有粘贴目标")
    for obj in targets:
        if obj.eiem_physics.kind == "GROUP":
            AUTHOR.ensure_author_native_fields(obj)
        validate_plan(obj, payload)
    if payload["scope"] == "PRESET":
        # Earlier project/file presets included rootRotation. It controls the
        # fixed parent's writeback and depends on the destination's topology.
        payload = dict(payload, fields=[record for record in payload["fields"]
                                       if record["path"] != full_path("rootRotation")])
    # Validate all targets first. Operators also provide one Blender Undo step.
    backups = [backup_parameters(obj) for obj in targets]
    try:
        for obj in targets:
            apply_parameters(obj, payload)
    except Exception:
        for obj, backup in zip(targets, backups):
            restore_parameters(obj, backup)
        raise


def delete_author_chain(obj):
    AUTHOR.document.require(obj and obj.eiem_physics.kind == "GROUP", "请选择新增物理链；源物理链请使用禁用组件")
    rig, identity = obj.eiem_physics.rig, obj.eiem_physics.identity
    tree = obj.eiem_native_physics.curve_mapping_tree
    action = obj.animation_data.action if obj.animation_data else None
    owned_action = action and (action.get(AUTHOR.AUTHOR_CURVE_ACTION_MARKER) == identity or
                              action.get(NATIVE.CURVE_ACTION_MARKER) == obj.eiem_native_physics.source_key)
    remaining = [item for item in objects_for(rig, "GROUPS") if item != obj]
    for scene in bpy.data.scenes:
        if scene.eiem_physics_editor_item == obj:
            scene.eiem_physics_editor_item = remaining[0] if remaining else None
        if scene.eiem_physics_group == obj:
            scene.eiem_physics_group = remaining[0] if remaining else None
    AUTHOR.remove_generated_visuals(obj)
    bpy.data.objects.remove(obj, do_unlink=True)
    if tree and tree.users == 0 and tree.get(NATIVE.CURVE_MAPPING_TREE_MARKER) == identity:
        bpy.data.node_groups.remove(tree)
    if owned_action and action.users == int(action.use_fake_user):
        bpy.data.actions.remove(action)
    # Bones and shared colliders belong to the rig, not to this group's UI.
    NATIVE.apply_visibility(bpy.context.scene)


class EFF_OT_physics_editor_action(bpy.types.Operator):
    bl_idname = "eiem.physics_editor_action"
    bl_label = "物理编辑操作"
    bl_options = {"REGISTER", "UNDO"}
    action: StringProperty()
    target: StringProperty()
    path: StringProperty()
    scope: StringProperty(default="ALL")

    def execute(self, context):
        try:
            obj = bpy.data.objects.get(self.target) if self.target else active_item(context)
            if self.action == "ACTIVATE":
                AUTHOR.document.require(obj is not None, "物理条目已删除")
                context.scene.eiem_physics_editor_item = obj
                if obj.eiem_physics.kind in GROUPS:
                    context.scene.eiem_physics_group = obj
                if context.mode == "OBJECT":
                    for selected in context.selected_objects:
                        selected.select_set(False)
                    obj.hide_set(False)
                    obj.select_set(True)
                    context.view_layer.objects.active = obj
                return {"FINISHED"}
            AUTHOR.document.require(obj is not None, "请选择物理条目")
            if self.action == "COPY":
                payload = capture_parameters(obj, self.scope)
                context.scene.eiem_physics_editor_clipboard = json.dumps(payload, ensure_ascii=False, allow_nan=False)
                self.report({"INFO"}, "已复制 %d 项参数、%d 条曲线；目标链的骨骼和碰撞引用保留" %
                            (len(payload["fields"]), len(payload["curves"])))
            elif self.action == "PASTE":
                payload = json.loads(context.scene.eiem_physics_editor_clipboard)
                targets = parameter_targets(context, obj)
                paste_to_targets(targets, payload)
                self.report({"INFO"}, "已粘贴到 %d 个物理组" % len(targets))
            elif self.action == "DELETE_CHAIN":
                delete_author_chain(obj)
                self.report({"INFO"}, "已删除新增物理链及预览；骨骼和共享碰撞体保留")
            elif self.action == "SAVE_PRESET":
                name = context.scene.eiem_physics_editor_preset_name.strip()
                AUTHOR.document.require(bool(name), "请填写预设名称")
                preset = add_scene_preset(context.scene, name, capture_parameters(obj, "PRESET"), "PROJECT")
                self.report({"INFO"}, "参数预设已保存到当前工程；应用时保留目标链的碰撞与拓扑")
            elif self.action in {"APPLY_PRESET", "DELETE_PRESET"}:
                presets = context.scene.eiem_physics_editor_presets
                index = context.scene.eiem_physics_editor_preset_index
                AUTHOR.document.require(0 <= index < len(presets), "请选择参数预设")
                if self.action == "APPLY_PRESET":
                    AUTHOR.document.require(compatible_preset(context.scene, index, obj),
                                            "请选择当前模拟类型的参数预设")
                    paste_to_targets(parameter_targets(context, obj), json.loads(presets[index].payload))
                    self.report({"INFO"}, "预设已应用；目标链原有碰撞引用与拓扑已保留")
                else:
                    AUTHOR.document.require(presets[index].source != "BUILTIN", "随插件提供的内置预设不能删除")
                    presets.remove(index)
                    set_scene_preset_index(context.scene, min(index, len(presets) - 1))
            elif self.action == "RESET":
                if NATIVE.is_native(obj):
                    raw = NATIVE.source.get_field(NATIVE.record(obj)["fields"], tuple(self.path.split(".")))
                    if isinstance(raw, dict) and "m_Curve" in raw.get("curve", {}):
                        payload = {"scope": "ALL", "fields": [
                            {"path": self.path + ".value", "floating": True, "value": raw["value"]},
                            {"path": self.path + ".useCurve", "floating": False, "value": int(raw["useCurve"])}],
                            "curves": {self.path: copy.deepcopy(raw["curve"]["m_Curve"])}}
                        apply_parameters(obj, payload)
                    elif isinstance(raw, dict) and set(raw) == {"x", "y", "z"}:
                        for axis in "xyz":
                            NATIVE.set_native_number(obj, self.path + "." + axis, raw[axis])
                    elif isinstance(raw, dict) and set(raw) == {"value", "use"}:
                        NATIVE.set_native_number(obj, self.path + ".value", raw["value"])
                        NATIVE.set_native_number(obj, self.path + ".use", raw["use"])
                    else:
                        NATIVE.set_native_number(obj, self.path, raw)
                else:
                    field = NATIVE.native_field(obj, self.path)
                    if field is not None:
                        NATIVE.set_native_number(obj, self.path, json.loads(field.original))
                    else:
                        name = self.path.removeprefix("serializeData.")
                        write_number(obj, name, AUTHOR.document.DEFAULTS[name])
            else:
                raise ValueError("未知物理编辑操作")
            return {"FINISHED"}
        except Exception as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}


class EFF_OT_physics_preset_export(bpy.types.Operator, ExportHelper):
    bl_idname = "eiem.physics_preset_export"
    bl_label = "导出 Physics 预设"
    bl_options = {"REGISTER"}
    filename_ext = ".json"
    filter_glob: StringProperty(default="*.json", options={"HIDDEN"})
    target: StringProperty(options={"HIDDEN"})

    def invoke(self, context, event):
        obj = bpy.data.objects.get(self.target) if self.target else active_item(context)
        if obj:
            name = obj.eiem_physics.label or obj.name
            safe = "".join(char if char.isalnum() or char in "-_ " else "_" for char in name).strip()
            self.filepath = bpy.path.abspath("//") + safe + ".json"
        return ExportHelper.invoke(self, context, event)

    def execute(self, context):
        try:
            obj = bpy.data.objects.get(self.target) if self.target else active_item(context)
            AUTHOR.document.require(obj is not None and obj.eiem_physics.kind in GROUPS, "请选择物理链")
            name = context.scene.eiem_physics_editor_preset_name.strip() or obj.eiem_physics.label or obj.name
            document = make_preset_document(obj, name)
            Path(self.filepath).write_text(json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False),
                                           encoding="utf-8")
            self.report({"INFO"}, "已导出不含碰撞的 Physics 参数预设")
            return {"FINISHED"}
        except Exception as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}


class EFF_OT_physics_preset_import(bpy.types.Operator, ImportHelper):
    bl_idname = "eiem.physics_preset_import"
    bl_label = "导入 Physics 预设"
    bl_options = {"REGISTER", "UNDO"}
    filename_ext = ".json"
    filter_glob: StringProperty(default="*.json", options={"HIDDEN"})

    def execute(self, context):
        try:
            document = json.loads(Path(self.filepath).read_text(encoding="utf-8-sig"))
            name, payload = validate_preset_document(document)
            preset = add_scene_preset(context.scene, name, payload, "IMPORTED")
            context.scene.eiem_physics_editor_preset_name = preset.name
            self.report({"INFO"}, "预设已加入当前工程；选中目标链后应用")
            return {"FINISHED"}
        except Exception as error:
            self.report({"ERROR"}, str(error))
            return {"CANCELLED"}


class EFF_UL_physics_items(bpy.types.UIList):
    def filter_items(self, context, data, propname):
        items = getattr(data, propname)
        query = self.filter_name.casefold().strip()
        return ([self.bitflag_filter_item if not query or query in
                 (item.name + item.eiem_physics.label).casefold() else 0 for item in items], [])

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.prop(item.eiem_physics, "editor_selected", text="")
        op = row.operator("eiem.physics_editor_action", text=item.eiem_physics.label or item.name,
                          emboss=False, depress=context.scene.eiem_physics_editor_item == item)
        op.action, op.target = "ACTIVATE", item.name
        row.label(text="源" if NATIVE.is_native(item) else "新增")
        row.prop(item.eiem_physics, "editor_pinned", text="", icon="PINNED", emboss=False)
        row.prop(item.eiem_physics, "editor_hidden", text="", icon="HIDE_ON" if item.eiem_physics.editor_hidden else "HIDE_OFF", emboss=False)


def draw_parameter(layout, obj, path, label, kind):
    if not parameter_available(obj, path, kind):
        return
    row = layout.row(align=True)
    if obj.eiem_physics.kind in GROUPS:
        targets = parameter_targets(bpy.context, obj)
        checked_path = path + ".value" if kind in {"CURVE", "LIMIT"} else path
        if kind != "VECTOR" and len(targets) > 1 and any(
                not has_parameter(target, checked_path) or read_number(target, checked_path) != read_number(obj, checked_path)
                for target in targets):
            row.label(text="混合", icon="SELECT_SUBTRACT")
    proxy = obj.eiem_physics_editor_values
    toggle = MOTION_TOGGLES.get(path)
    enabled = not toggle or not has_parameter(obj, toggle) or bool(read_number(obj, toggle))
    if not enabled:
        row.enabled = False
        layout = layout.column()
        layout.enabled = False
    if kind == "LIMIT":
        row.prop(proxy, property_name(path + ".use"), text="")
        values = row.row()
        values.enabled = bool(read_number(obj, path + ".use"))
        values.prop(proxy, property_name(path + ".value"), text=label)
        reset_path = full_path(path)
        if NATIVE.is_native(obj):
            op = row.operator("eiem.physics_editor_action", text="", icon="LOOP_BACK")
            op.action, op.path, op.target = "RESET", reset_path, obj.name
        return
    if kind == "CURVE":
        row.prop(proxy, property_name(path + ".value"), text=label)
        row.prop(proxy, property_name(path + ".useCurve"), text="曲线", toggle=True)
        reset_path = full_path(path) if NATIVE.is_native(obj) else full_path(path + ".value")
    else:
        row.prop(proxy, property_name(path), text=label)
        reset_path = full_path(path)
    if NATIVE.is_native(obj) or NATIVE.native_field(obj, reset_path) or path in AUTHOR.document.PARAMETERS:
        op = row.operator("eiem.physics_editor_action", text="", icon="LOOP_BACK")
        op.action, op.path, op.target = "RESET", reset_path, obj.name
    if kind == "CURVE" and read_number(obj, path + ".useCurve"):
        node = NATIVE.curve_mapping_node(obj, full_path(path))
        if node:
            box = layout.box()
            box.label(text="代理深度 0～1 → 倍率" if cloth_type(obj) == AUTHOR.document.MESH_CLOTH
                      else "组内基线深度 0～1 → 倍率")
            if len(parameter_targets(bpy.context, obj)) > 1:
                box.label(text="曲线编辑当前组；批量曲线使用复制/粘贴")
            box.template_curve_mapping(node, "mapping", type="NONE")
            NATIVE.draw_curve_distribution(box, obj, full_path(path))


def draw_group_structure(layout, obj, context):
    if obj.eiem_physics.kind == "GROUP":
        layout.operator("eiem.physics_edit", text="选择本组骨骼").action = "SELECT_BONES"
        mode = read_number(obj, "connectionMode")
        if parameter_applies(cloth_type(obj), "connectionMode") and has_parameter(obj, "connectionMode"):
            layout.prop(obj.eiem_physics_editor_values, property_name("connectionMode"))
        nodes = obj.eiem_physics.nodes
        roots = [i for i, item in enumerate(nodes) if item.role == "FIXED"]
        lookup = AUTHOR.bones(obj.eiem_physics.rig)
        for index, item in enumerate(nodes):
            found = lookup.get(item.bone_id)
            row = layout.row(align=True)
            row.prop(item, "role", text=found[0].name if found else "骨骼已删除")
            if mode in (2, 3) and index in roots and index != roots[0]:
                op = row.operator("eiem.physics_edit", text="", icon="TRIA_UP")
                op.action, op.index = "MOVE_ROOT_UP", index
        if mode in (2, 3):
            layout.label(text="游戏按当前固定根顺序连接相邻骨链")
        elif mode == 1:
            layout.label(text="游戏根据骨骼分布生成布面")
        row = layout.row(align=True)
        row.operator("eiem.physics_edit", text="加入所选骨骼").action = "ADD_NODES"
        row.operator("eiem.physics_edit", text="移除所选骨骼").action = "REMOVE_NODES"
        layout.label(text="支持多个固定根；各分支共享本组参数")
    else:
        payload, component = NATIVE.snapshot(obj), NATIVE.record(obj)
        transforms = {t["identity"]: t for t in payload["transforms"]}
        for identity in NATIVE.source.referenced_sources(component, NATIVE.source.ROOT_REFERENCE, "Transform"):
            path = transforms[identity]["bone"]
            row = layout.row(align=True)
            row.label(text=path.rsplit("/", 1)[-1] or "根")
            op = row.operator("eiem.select_native_physics_bones", text="选择链")
            op.root_source, op.target = identity, obj.name
        ignored = NATIVE.source.referenced_sources(component, NATIVE.source.IGNORE_REFERENCE, "Transform")
        layout.label(text="排除子树：%d · 来源结构保留" % len(ignored))
        if cloth_type(obj) == AUTHOR.document.BONE_SPRING:
            layout.label(text="骨骼弹簧使用骨链连接，根部弹簧与子骨摆动分别设置")
        layout.label(text="源节点选择写回待确认，当前仅显示映射")
        if obj.get(NATIVE.SELECTION_PREVIEW_ERROR):
            layout.label(text="源点绑定未确认；显示原始点与骨骼层级", icon="INFO")
            layout.label(text="本组骨骼深度/半径/角度预览不可用；参数仍可编辑")
    sample = AUTHOR.active_group_node_sample(context, obj)
    if sample:
        box = layout.box()
        box.label(text="当前骨骼：%s · %s" % (sample["bone"].name, {"FIXED": "固定", "MOVE": "运动", "IGNORE": "忽略"}[sample["role"]]))
        box.label(text="预览基线深度 %.3f" % sample["depth"])
        for parameter in ("radius", "angleLimitConstraint.limitAngle"):
            if has_parameter(obj, parameter + ".value"):
                depth = sample["depth"]
                value = NATIVE.curve_parameter_value(obj, full_path(parameter), depth) if NATIVE.is_parameter_group(obj) else read_number(obj, parameter + ".value")
                box.label(text="%s：%.5g（配置预览）" % ("模拟厚度" if parameter == "radius" else "允许角度", value))


def draw_collision_list(layout, obj):
    box = layout.box()
    box.label(text="本组引用的碰撞体：%d" % len(obj.eiem_physics.colliders))
    for index, ref in enumerate(obj.eiem_physics.colliders):
        row = box.row(align=True)
        if ref.object:
            op = row.operator("eiem.physics_editor_action", text=ref.object.eiem_physics.label or ref.object.name)
            op.action, op.target = "ACTIVATE", ref.object.name
        else:
            row.label(text="引用已失效", icon="ERROR")
        if obj.eiem_physics.kind == "GROUP":
            op = row.operator("eiem.physics_edit", text="", icon="X")
            op.action, op.index = "UNLINK", index
    if obj.eiem_physics.kind == "GROUP":
        row = box.row(align=True)
        row.prop(obj.eiem_physics, "collider_candidate", text="")
        row.operator("eiem.physics_edit", text="加入").action = "LINK_CANDIDATE"
    else:
        box.label(text="来源引用保留；结构写回接入后开放修改")


def draw_collider(layout, obj):
    if obj.eiem_physics.kind == "COLLIDER":
        p = obj.eiem_physics
        layout.prop(p, "shape")
        layout.prop(obj, "location", text="局部中心")
        layout.prop(p, "radius")
        if p.shape == "CAPSULE":
            layout.prop(p, "separate_radii")
            if p.separate_radii:
                layout.prop(p, "end_radius")
            layout.prop(obj.eiem_physics_editor_values, "collider_length")
            layout.prop(p, "aligned_on_center")
        row = layout.row(align=True)
        row.operator("eiem.physics_edit", text="重绑活动骨骼").action = "REBIND_ACTIVE"
        row.operator("eiem.physics_edit", text="删除及解除引用").action = "DELETE_COLLIDER"
    else:
        kind = NATIVE.record(obj)["type"]
        layout.label(text="绑定骨骼：" + NATIVE.record(obj)["bone"])
        layout.prop(obj.eiem_physics_editor_values, "collider_center")
        if kind != "BeyondBonePlaneCollider":
            for path, label, field_kind in COLLIDER_FIELDS:
                if kind == "BeyondBoneSphereCollider" and path != "size.x":
                    continue
                if path == "size.y" and not read_number(obj, "radiusSeparation"):
                    continue
                row = layout.row()
                row.prop(obj.eiem_physics_editor_values, property_name(path), text="半径" if kind == "BeyondBoneSphereCollider" else label)
        else:
            layout.label(text="无限平面；预览方块不限定碰撞范围")
    users = [group for group in objects_for(obj.eiem_physics.rig, "GROUPS")
             if any(ref.object == obj for ref in group.eiem_physics.colliders)]
    layout.label(text="此碰撞体被 %d 个组共享" % len(users))
    for group in users:
        op = layout.operator("eiem.physics_editor_action", text=group.eiem_physics.label or group.name)
        op.action, op.target = "ACTIVATE", group.name


class EFF_PT_physics_editor(bpy.types.Panel):
    bl_label = "物理"
    bl_idname = "EFF_PT_physics_editor"
    bl_space_type, bl_region_type, bl_category = "VIEW_3D", "UI", "EFF"

    def draw(self, context):
        layout, scene = self.layout, context.scene
        rig = rig_of_context(context)
        if scene.eiem_physics_editor_category != "COLLIDERS":
            layout.prop(scene, "eiem_physics_group", text="当前组")
        layout.menu("EFF_MT_physics_create", text="创建 / 导入", icon="ADD")
        if not rig:
            layout.label(text="选择骨架或物理条目")
            return
        layout.label(text="骨架：" + rig.name)
        layout.prop(scene, "eiem_physics_editor_category", expand=True)
        if scene.eiem_physics_editor_category == "COLLIDERS":
            create = layout.box()
            create.label(text="创建独立碰撞体", icon="ADD")
            create.label(text="先在 Rig 上选择目标骨骼；碰撞体创建后不会自动加入任何物理组")
            row = create.row(align=True)
            row.operator("eiem.physics_edit", text="添加球体", icon="MESH_UVSPHERE").action = "SPHERE"
            row.operator("eiem.physics_edit", text="添加胶囊", icon="MESH_CAPSULE").action = "CAPSULE"
        collection = role_collection(rig, scene.eiem_physics_editor_category)
        if collection:
            layout.template_list("EFF_UL_physics_items", "", collection, "objects", scene,
                                 "eiem_physics_editor_index", rows=4)
        obj = active_item(context)
        if obj:
            layout.label(text="编辑：" + (obj.eiem_physics.label or obj.name))
            layout.prop(obj.eiem_physics, "label")
            if obj.eiem_physics.kind == "GROUP":
                op = layout.operator("eiem.physics_editor_action", text="删除物理组", icon="TRASH")
                op.action, op.target = "DELETE_CHAIN", obj.name
            if NATIVE.is_native(obj):
                layout.prop(obj.eiem_native_physics, "disabled", text="禁用游戏组件")
            if obj.eiem_physics.kind in COLLIDERS:
                draw_collider(layout, obj)
            elif obj.eiem_physics.mesh_cloth:
                layout.label(text="实验网格布料已暂停，工程数据仍保留", icon="INFO")
            elif obj.eiem_physics.kind in GROUPS:
                mode = cloth_type(obj)
                mesh_cloth = mode == AUTHOR.document.MESH_CLOTH
                layout.label(text="模拟类型：" + CLOTH_TYPE_NAMES.get(mode, str(mode)))
                row = layout.row(align=True)
                op = row.operator("eiem.physics_editor_action", text="复制全部参数")
                op.action, op.scope = "COPY", "ALL"
                op = row.operator("eiem.physics_editor_action", text="粘贴到所选（%d）" % len(parameter_targets(context, obj)))
                op.action = "PASTE"
                layout.label(text="物理参数预设")
                preset_index = scene.eiem_physics_editor_preset_index
                layout.prop(scene, "eiem_physics_editor_preset_choice", text="预设")
                preset_available = compatible_preset(scene, preset_index, obj)
                if preset_available:
                    source = scene.eiem_physics_editor_presets[preset_index].source
                    source_label = {"BUILTIN": "随插件提供", "IMPORTED": "从文件导入", "PROJECT": "当前工程"}.get(source, "")
                    if source_label:
                        layout.label(text=source_label)
                layout.prop(scene, "eiem_physics_editor_preset_name", text="名称")
                row = layout.row(align=True)
                row.operator("eiem.physics_editor_action", text="新增 / 更新预设", icon="ADD").action = "SAVE_PRESET"
                actions = row.row(align=True)
                actions.enabled = preset_available
                actions.operator("eiem.physics_editor_action", text="应用预设", icon="CHECKMARK").action = "APPLY_PRESET"
                actions.operator("eiem.physics_editor_action", text="删除预设", icon="TRASH").action = "DELETE_PRESET"
                row = layout.row(align=True)
                row.operator("eiem.physics_preset_import", text="导入预设文件", icon="IMPORT")
                op = row.operator("eiem.physics_preset_export", text="导出当前组预设", icon="EXPORT")
                op.target = obj.name
                layout.prop(scene, "eiem_physics_editor_tab", expand=True)
                layout.prop(scene, "eiem_physics_editor_search", text="查找参数", icon="VIEWZOOM")
                tab = scene.eiem_physics_editor_tab
                if tab == "STRUCTURE":
                    if mesh_cloth:
                        layout.label(text="沿用游戏组件的布料选区与代理")
                        draw_collision_list(layout, obj)
                    else:
                        draw_group_structure(layout, obj, context)
                else:
                    row = layout.row(align=True)
                    op = row.operator("eiem.physics_editor_action", text="复制当前区参数")
                    op.action, op.scope = "COPY", tab
                    search = scene.eiem_physics_editor_search.casefold().strip()
                    for _, label, fields in visible_parameter_sections(obj, tab, search):
                        if search:
                            body = layout.box()
                            body.label(text=label)
                        else:
                            expanded = label in {"基础动力", "根部弹簧", "角度恢复", "角度限制", "身体碰撞"} or (
                                mesh_cloth and label == "运动范围")
                            header, body = layout.panel("eiem_physics_section_" + label, default_closed=not expanded)
                            header.label(text=label)
                        if body:
                            for path, name, kind in fields:
                                draw_parameter(body, obj, path, name, kind)
                    if tab == "COLLISION":
                        draw_collision_list(layout, obj)
                    elif tab == "ADVANCED" and len(obj.eiem_native_physics.fields):
                        NATIVE.draw_parameter_fields(layout, obj, "BeyondBoneCloth")
        header, body = layout.panel("eiem_physics_visibility", default_closed=True)
        header.label(text="视口显示（不影响游戏启用）")
        if body:
            body.prop(scene, "eiem_physics_visibility", text="范围")
            body.prop(scene, "eiem_physics_preview_style", text="样式")
            body.prop(scene, "eiem_physics_xray")
        header, body = layout.panel("eiem_physics_files", default_closed=True)
        header.label(text="物理作者文件")
        if body:
            body.operator("eiem.export_physics", text="导出所选物理作者数据")


CLASSES = (EFF_PG_physics_editor_values, EFF_PG_physics_editor_preset, EFF_UL_physics_items,
           EFF_OT_physics_editor_action, EFF_OT_physics_preset_export, EFF_OT_physics_preset_import,
           EFF_PT_physics_editor)
SCENE_PROPERTIES = ("eiem_physics_editor_item", "eiem_physics_editor_category", "eiem_physics_editor_index",
                    "eiem_physics_editor_tab", "eiem_physics_editor_search", "eiem_physics_editor_clipboard",
                    "eiem_physics_editor_presets", "eiem_physics_editor_preset_index",
                    "eiem_physics_editor_preset_choice", "eiem_physics_editor_preset_name")


def register(author, native):
    global AUTHOR, NATIVE
    AUTHOR, NATIVE = author, native
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Object.eiem_physics_editor_values = PointerProperty(type=EFF_PG_physics_editor_values)
    bpy.types.Scene.eiem_physics_editor_item = PointerProperty(type=bpy.types.Object,
        poll=lambda self, obj: obj.eiem_physics.kind in GROUPS | COLLIDERS,
        update=NATIVE.visibility_updated)
    bpy.types.Scene.eiem_physics_editor_category = EnumProperty(items=(
        ("GROUPS", "物理组", ""), ("COLLIDERS", "碰撞体", "")), update=list_index_updated)
    bpy.types.Scene.eiem_physics_editor_index = IntProperty(default=0, update=list_index_updated)
    bpy.types.Scene.eiem_physics_editor_tab = EnumProperty(items=(
        ("STRUCTURE", "结构", ""), ("DYNAMICS", "动力", ""),
        ("COLLISION", "碰撞", ""), ("ADVANCED", "高级", "")), default="DYNAMICS")
    bpy.types.Scene.eiem_physics_editor_search = StringProperty(update=search_updated)
    bpy.types.Scene.eiem_physics_editor_clipboard = StringProperty(options={"HIDDEN"})
    bpy.types.Scene.eiem_physics_editor_presets = CollectionProperty(type=EFF_PG_physics_editor_preset)
    bpy.types.Scene.eiem_physics_editor_preset_index = IntProperty(default=0)
    bpy.types.Scene.eiem_physics_editor_preset_choice = EnumProperty(
        name="预设", items=preset_enum_items, get=preset_choice_get, set=preset_choice_set)
    bpy.types.Scene.eiem_physics_editor_preset_name = StringProperty(name="预设名称")
    if _physics_preset_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_physics_preset_load_post)
    if not refresh_bundled_presets() and not bpy.app.timers.is_registered(_physics_preset_refresh_timer):
        bpy.app.timers.register(_physics_preset_refresh_timer, first_interval=0.1)


def unregister():
    if _physics_preset_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_physics_preset_load_post)
    if bpy.app.timers.is_registered(_physics_preset_refresh_timer):
        bpy.app.timers.unregister(_physics_preset_refresh_timer)
    del bpy.types.Object.eiem_physics_editor_values
    for name in SCENE_PROPERTIES:
        delattr(bpy.types.Scene, name)
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
    global AUTHOR, NATIVE
    AUTHOR = NATIVE = None
    _ENUM_ITEM_CACHE.clear()
    _PRESET_ENUM_ITEM_CACHE.clear()
