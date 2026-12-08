"""Build editable EFF Actions from VMD using the existing animation group model."""
from array import array
import math
from pathlib import Path
from types import SimpleNamespace

import bpy
import numpy as np
from bpy.props import BoolProperty, EnumProperty, IntProperty, StringProperty
from bpy_extras.io_utils import ImportHelper
from mathutils import Vector

if __package__:
    from . import eiem_animation, eiem_vmd, eiem_vmd_face, eiem_vmd_retarget
else:
    import eiem_animation
    import eiem_vmd
    import eiem_vmd_face
    import eiem_vmd_retarget


def _write_curve(curves, path, index, frames, values, group):
    coordinates = array('f', (number for point in zip(frames, values) for number in point))
    if not all(map(math.isfinite, coordinates)):
        raise ValueError('转换后的 VMD 曲线超出数值范围：' + path)
    curve = curves.new(data_path=path, index=index, group_name=group)
    curve.keyframe_points.add(len(frames))
    curve.keyframe_points.foreach_set('co', coordinates)
    for point in curve.keyframe_points:
        point.interpolation = 'LINEAR'
    curve.update()


def _sparse_indices(frames, values, error, tolerance, protected=()):
    """Fit a shared timeline for all components, measuring every reference pose."""
    # For long rotation intervals, compare squared chord lengths in bulk.
    # Angular error is monotonically increasing with that distance here.
    bulk = error is _quaternion_error and len(frames) > 64
    if bulk:
        frame_array = np.asarray(frames, dtype=np.float64)
        rotations = np.asarray([tuple(value) for value in values], dtype=np.float64)
        chord_limit = (2 * math.sin(tolerance / 4)) ** 2
    keep = {0, len(frames) - 1, *protected}
    boundaries = sorted(keep)
    intervals = list(zip(boundaries, boundaries[1:]))
    while intervals:
        first, last = intervals.pop()
        a, b = values[first], values[last]
        start = frames[first]
        span = frames[last] - start
        worst, split = tolerance, None
        if bulk and last - first > 10:
            inner = slice(first + 1, last)
            phase = (frame_array[inner] - start) / span
            estimate = rotations[first] + phase[:, None] * (rotations[last] - rotations[first])
            length = np.sqrt(np.einsum('ij,ij->i', estimate, estimate))
            # An exact zero can occur between antipodal endpoints. The scalar
            # comparison assigns it an angular error of π (chord squared of 2).
            np.divide(estimate, length[:, None], out=estimate, where=length[:, None] != 0)
            delta = estimate - rotations[inner]
            deviations = np.einsum('ij,ij->i', delta, delta)
            deviations[length == 0] = 2
            np.minimum(deviations, 4, out=deviations)
            index = int(deviations.argmax())
            if deviations[index] < chord_limit - 1e-14:
                continue
            if deviations[index] > chord_limit + 1e-14:
                split = first + 1 + index
        # Short intervals and cases very close to the tolerance use the
        # original scalar metric.
        if split is None:
            for index in range(first + 1, last):
                deviation = error(a, b, values[index], (frames[index] - start) / span)
                if deviation > worst:
                    worst, split = deviation, index
        if split is not None:
            keep.add(split)
            intervals.extend(((first, split), (split, last)))
    return sorted(keep)


def _vector_error(a, b, value, phase):
    return (a.lerp(b, phase) - value).length


def _quaternion_error(a, b, value, phase):
    # Blender interpolates individual quaternion components and normalizes the
    # resulting rotation. Measure the angular error without float32 acos near 1.
    components = [x + (y - x) * phase for x, y in zip(a, b)]
    norm = math.hypot(*components)
    if not norm:
        return math.pi
    chord = math.hypot(*(component / norm - target for component, target in zip(components, value)))
    return 4 * math.asin(min(1, chord / 2))


def _write_pose(curves, rig, frames, samples, protected_by_bone=None):
    for name, values in samples.items():
        bone = rig.pose.bones[name]
        mode = bone.rotation_mode
        if mode == 'AXIS_ANGLE':
            raise ValueError('VMD 目标骨骼请使用四元数或欧拉旋转：' + bone.name)
        rotations = []
        last = None
        for _location, rotation, _scale in values:
            if mode == 'QUATERNION':
                if last is not None and last.dot(rotation) < 0:
                    rotation.negate()
            else:
                rotation = rotation.to_euler(mode, last) if last is not None else rotation.to_euler(mode)
            last = rotation
            rotations.append(rotation)
        quaternion = mode == 'QUATERNION'
        fields = [('rotation_quaternion' if quaternion else 'rotation_euler', rotations,
                   _quaternion_error if quaternion else _vector_error, math.radians(.1))]
        for source, field, neutral in ((0, 'location', 0), (2, 'scale', 1)):
            vectors = [row[source] for row in values]
            if any(abs(component - neutral) > 1e-7 for vector in vectors for component in vector):
                fields.append((field, vectors, _vector_error, .0002 if source == 0 else .0001))
        for field, vectors, error, tolerance in fields:
            path = bone.path_from_id(field)
            # Euler values lack Vector.lerp. Keep their representation intact
            # until this point so to_euler can choose the nearest winding.
            if field == 'rotation_euler':
                vectors = [Vector(value) for value in vectors]
            indices = (range(len(frames)) if protected_by_bone is None else
                       _sparse_indices(frames, vectors, error, tolerance, protected_by_bone.get(name, ())))
            key_frames = [frames[i] for i in indices]
            for component in range(len(vectors[0])):
                _write_curve(curves, path, component, key_frames,
                             [vectors[i][component] for i in indices], name)


def _weight_points(tracks, start, end, low, high):
    """Preserve the exact linear envelope, including crossings and clamp edges."""
    weighted = [(item if isinstance(item, tuple) else (item, 1.0)) for item in tracks]
    frames = sorted({start, end} | {f for track, _ in weighted for f in track.frames if start < f < end})
    points = set(frames)
    values = [tuple(track.weight(frame) * scale for track, scale in weighted) + (low, high) for frame in frames]
    for index, (first, last) in enumerate(zip(frames, frames[1:])):
        a, b = values[index:index + 2]
        for right in range(1, len(a)):
            for left in range(right):
                delta_a, delta_b = a[left] - a[right], b[left] - b[right]
                if delta_a * delta_b < 0:
                    points.add(first + (last - first) * delta_a / (delta_a - delta_b))
    frames = sorted(points)
    values = [min(high, max(low, *(track.weight(frame) * scale for track, scale in weighted))) for frame in frames]
    indices = _sparse_indices(frames, values, lambda a, b, value, t: abs(a + (b - a) * t - value), 1e-6)
    return [(frames[i], values[i]) for i in indices]


def _toggle_edges(track, start, end):
    previous = True
    for frame, value in zip(track.frames, track.values):
        if value != previous and start < frame <= end:
            yield frame
        previous = value


def _selected_shape_keys(context, rig, morphs):
    result = {}
    for obj in context.selected_objects:
        if obj.type != 'MESH' or obj.find_armature() != rig:
            continue
        keys = obj.data.shape_keys
        if not keys or not obj.data.get('eiem_section') or keys.library or obj.data.library:
            continue
        tracks = {}
        for key in keys.key_blocks:
            name = eiem_vmd.normalize(key.name)
            if key != keys.reference_key and name in morphs:
                tracks[key.name] = name
        if tracks:
            result.setdefault(keys, (obj, tracks))
    return result


def import_motion(context, model, filepath, *, avatar_path='', face_map_path='', factor=0.0, in_place=True,
                  bake_ik=True, use_shape_keys=False, start=0, end=-1, rate=60):
    rig = eiem_animation.target_armature(context)
    if rig.library or rig.data.library:
        raise ValueError('请先把链接骨架转成本地对象')
    if rate not in (30, 60) or not math.isfinite(factor) or factor < 0 or start < 0 or end < -1:
        raise ValueError('VMD 采样率、位移比例或帧范围无效')
    motion = eiem_vmd.read(filepath)
    bones = eiem_vmd_retarget.source_bones(rig)
    if not bones:
        raise ValueError('请选择 EFF 导入的游戏骨架或绑定该骨架的网格')
    body = eiem_vmd_retarget.body_plan(motion, bones, bake_ik)
    native_controls, mapped_face = eiem_vmd_face.map_vmd_morphs(
        motion.morphs, avatar_path=avatar_path, map_path=face_map_path)
    remaining_morphs = motion.morphs.keys() - mapped_face
    shapes = _selected_shape_keys(context, rig, remaining_morphs) if use_shape_keys else {}
    mapped_shapes = {name for _, tracks in shapes.values() for name in tracks.values()}
    if not (body.used or mapped_shapes or mapped_face):
        raise ValueError('没有可映射的角色轨道。可为其他表情启用所选网格的同名形态键。')

    toggles = [motion.ik[key] for name, _, toe, _ in body.legs
               for key in (name, toe) if key in motion.ik]
    channels = ([motion.bones[name] for name in body.used] +
                [motion.morphs[name] for name in mapped_shapes | mapped_face] + toggles)
    last = max(track.frames[-1] for track in channels)
    end = last if end == -1 else min(end, last)
    if end < start:
        raise ValueError('起始帧超出已映射的 VMD 轨道范围')
    scene = context.scene
    fps = scene.render.fps / scene.render.fps_base

    def scene_frame(frame):
        return 1 + (frame - start) * fps / 30

    # Use a denser reference only for fitting the retargeted body. The export
    # sample rate is a separate setting, and face/shape curves have exact keys.
    samples = {start, end}
    protected = {}
    if body.used:
        samples.update(start + i * .5 for i in range(2 * (end - start) + 1))
        samples.update(frame for name in body.used for frame in motion.bones[name].frames
                       if start <= frame <= end)
        for name, _, toe, chain in body.legs:
            edges = {frame for key in (name, toe) if key in motion.ik
                     for frame in _toggle_edges(motion.ik[key], start, end)}
            edge_samples = edges | {frame - .01 for frame in edges}
            samples.update(edge_samples)
            for bone in chain[:3]:
                protected[bone.name] = edge_samples
    source_frames = sorted(samples)
    frames = [scene_frame(frame) for frame in source_frames]
    protected_indices = {name: {i for i, frame in enumerate(source_frames) if frame in edges}
                         for name, edges in protected.items()}
    poses = eiem_vmd_retarget.sample_body(motion, body, bones, source_frames,
                                         factor or eiem_vmd_retarget.distance_scale(bones),
                                         in_place, eiem_vmd.bezier)
    action = bpy.data.actions.new('VMD_' + Path(filepath).stem)
    action.use_fake_user = True
    action['eiem_vmd_model'] = motion.model
    action['eiem_vmd_source_range'] = (start, end)
    created_properties = []
    try:
        strip = action.layers.new('VMD').strips.new(type='KEYFRAME')
        plan = []

        def channel_bag(owner, kind, target_type, names):
            slot = action.slots.new(id_type=target_type, name=owner.name)
            descriptor = (SimpleNamespace(action=action, slot_handle=slot.handle), names,
                          frames[0], frames[-1])
            plan.append(dict(owner=owner, kind=kind, descriptor=descriptor, new_channels=names,
                             action=action, start=frames[0], end=frames[-1]))
            return strip.channelbag(slot, ensure=True).fcurves

        if poses or native_controls:
            curves = channel_bag(rig, 'BONE', 'OBJECT', [*poses, *native_controls])
            _write_pose(curves, rig, frames, poses, protected_indices)
            for name, tracks in native_controls.items():
                key = eiem_vmd_face.CONTROL_PREFIX + name
                if key not in rig:
                    eiem_vmd_face.ensure_property(rig, name)
                    created_properties.append(key)
                points = _weight_points(tracks, start, end, 0, 1)
                _write_curve(curves, eiem_vmd_face.control_path(name), 0,
                             [scene_frame(frame) for frame, _ in points],
                             [value for _, value in points], '游戏表情')
        for keys, (obj, tracks) in shapes.items():
            curves = channel_bag(obj, 'SHAPE', 'KEY', list(tracks))
            for name, source in tracks.items():
                key = keys.key_blocks[name]
                points = _weight_points([motion.morphs[source]], start, end, key.slider_min, key.slider_max)
                _write_curve(curves, key.path_from_id('value'), 0,
                             [scene_frame(frame) for frame, _ in points],
                             [value for _, value in points], '形态键')
        original_group = scene.eiem_animation_group
        clip = model.create_action_from_plan(plan, sample_rate=rate, frame_range=(frames[0], frames[-1]))
        try:
            if poses or native_controls:
                member = model.bone_member_clip(clip.identity, rig)
                member.game_clock = bool(poses)
                member.face_avatar_path = avatar_path
            model.set_active_group(context, clip.identity)
        except Exception:
            model.remove_group(clip.identity)
            scene.eiem_animation_group = original_group
            raise
    except Exception:
        bpy.data.actions.remove(action)
        for key in created_properties:
            del rig[key]
        raise
    return dict(action=action, group=clip.identity, bones=len(poses), shape_morphs=len(mapped_shapes),
                face_morphs=len(mapped_face), baked_ik=len(body.legs),
                unmapped_bones=sorted(motion.bones.keys() - body.used),
                unmapped_morphs=sorted(remaining_morphs - mapped_shapes), ignored=motion.ignored)


class EFF_OT_import_vmd(ImportHelper, bpy.types.Operator):
    bl_idname = 'eiem.import_vmd'
    bl_label = '导入 VMD 到游戏骨架'
    bl_options = {'UNDO', 'INTERNAL'}
    filename_ext = '.vmd'
    filter_glob: StringProperty(default='*.vmd', options={'HIDDEN'})
    switch_group: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    avatar_path: StringProperty(name='表情预览 Avatar JSON', subtype='FILE_PATH',
                                description='可选。用于 Blender 预览与按目标角色 Avatar 择优匹配表情控制器')
    face_map_path: StringProperty(name='自定义表情映射表 JSON', subtype='FILE_PATH',
                                  description='可选。覆盖或扩展内置 VMD 表情查表（EFF_VMD_FACE_MAP/1）')
    distance_scale: bpy.props.FloatProperty(name='VMD 位移比例', default=0, min=0, soft_max=1,
                                            description='0 按目标腿长自动换算，正值手动指定单位比例')
    in_place: BoolProperty(name='原地播放', default=True,
                           description='移除全亲和中心的水平移动，保留 Groove 的局部位移、高度与转身')
    bake_ik: BoolProperty(name='转换 VMD 脚部 IK', default=True,
                          description='将启用的 VMD 脚部目标转换为可编辑腿骨曲线，游戏 IK 仍正常求解')
    use_shape_keys: BoolProperty(name='使用所选网格的同名形态键', default=False, description='为没有原生游戏映射的表情使用同名形态键')
    start_frame: IntProperty(name='VMD 起始帧', default=0, min=0)
    end_frame: IntProperty(name='VMD 结束帧', default=-1, min=-1, description='-1 使用动作末帧')
    sample_rate: EnumProperty(name='游戏导出采样率', items=(('30', '30 fps', ''), ('60', '60 fps', '')), default='60')

    @classmethod
    def poll(cls, context):
        try:
            return bool(eiem_vmd_retarget.source_bones(eiem_animation.target_armature(context)))
        except ValueError:
            return False

    def draw(self, context):
        layout = self.layout
        for field in ('avatar_path', 'face_map_path', 'use_shape_keys', 'distance_scale', 'in_place',
                      'bake_ik', 'start_frame', 'end_frame', 'sample_rate'):
            layout.prop(self, field)

    def execute(self, context):
        if self.model.EFF_OT_animation_preview._saved:
            self.report({'ERROR'}, '请先停止正在播放的 EFF 预览')
            return {'CANCELLED'}
        try:
            switch_ui = self.model._addon.shortcut_ui
            group = switch_ui.require_group(context.scene, self.switch_group) if self.switch_group else None
            result = import_motion(
                context, self.model, self.filepath,
                avatar_path=bpy.path.abspath(self.avatar_path) if self.avatar_path else '',
                face_map_path=bpy.path.abspath(self.face_map_path) if self.face_map_path else '',
                factor=self.distance_scale, in_place=self.in_place, bake_ik=self.bake_ik,
                use_shape_keys=self.use_shape_keys, start=self.start_frame, end=self.end_frame,
                rate=int(self.sample_rate))
            if group is not None:
                switch_ui.add_operation(context.scene, group, 'ANIMATION', result['group'])
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RuntimeError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        self.report({'INFO'}, '已导入 {} 根骨骼、{} 条形态键、{} 条游戏表情，转换 {} 条腿部 IK'.format(
            result['bones'], result['shape_morphs'], result['face_morphs'], result['baked_ik']))
        if result['unmapped_bones'] or result['unmapped_morphs'] or result['ignored']:
            self.report({'WARNING'}, '略过 {} 条骨骼、{} 条表情轨道{}'.format(
                len(result['unmapped_bones']), len(result['unmapped_morphs']),
                ('及' + '、'.join(result['ignored'])) if result['ignored'] else ''))
        return {'FINISHED'}
