"""Build editable EFF Actions from VMD using the existing animation group model."""
from array import array
import math
from pathlib import Path
from types import SimpleNamespace

import bpy
import numpy as np
from bpy.props import BoolProperty, EnumProperty, IntProperty, StringProperty
from bpy_extras.io_utils import ImportHelper
from mathutils import Euler, Matrix, Quaternion, Vector

if __package__:
    from . import eiem_animation, eiem_vmd, eiem_vmd_face, eiem_vmd_retarget
else:
    import eiem_animation
    import eiem_vmd
    import eiem_vmd_face
    import eiem_vmd_retarget


def _write_curve(curves, path, index, frames, values, group, constant_indices=()):
    coordinates = array('f', (number for point in zip(frames, values) for number in point))
    if not all(map(math.isfinite, coordinates)):
        raise ValueError('转换后的 VMD 曲线超出数值范围：' + path)
    curve = curves.new(data_path=path, index=index, group_name=group)
    curve.keyframe_points.add(len(frames))
    curve.keyframe_points.foreach_set('co', coordinates)
    const_set = set(constant_indices)
    for i, point in enumerate(curve.keyframe_points):
        point.interpolation = 'CONSTANT' if i in const_set else 'LINEAR'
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
                  bake_ik=True, use_shape_keys=False, start=0, end=-1, rate=60,
                  rig=None, compensation=None, name_suffix=''):
    if rig is None:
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
                                         in_place, eiem_vmd.bezier, compensation=compensation)
    action_name = 'VMD_' + Path(filepath).stem + (f'_{name_suffix}' if name_suffix else '')
    action = bpy.data.actions.new(action_name)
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


def sample_vmd_camera_frame(track, frame, scale):
    """Evaluate a VMD camera Track at VMD frame into Blender (location, quaternion, fov_deg, is_cut)."""
    frames = track.frames
    values = track.values
    # Locate interval [left, right] with exact 1-frame hard-cut detection.
    from bisect import bisect_right
    idx = bisect_right(frames, frame)
    if idx == 0:
        d, pos, rot, _interp, fov, _ortho = values[0]
        is_cut = False
    elif idx >= len(frames):
        d, pos, rot, _interp, fov, _ortho = values[-1]
        is_cut = False
    else:
        f0, f1 = frames[idx - 1], frames[idx]
        d0, p0, r0, _i0, fov0, _o0 = values[idx - 1]
        d1, p1, r1, i1, fov1, _o1 = values[idx]
        is_cut = (f1 - f0) <= 1
        if is_cut or frame <= f0:
            d, pos, rot, fov = d0, p0, r0, float(fov0)
        else:
            phase = (frame - f0) / (f1 - f0)
            tx = eiem_vmd.camera_bezier(i1, 0, phase)
            ty = eiem_vmd.camera_bezier(i1, 1, phase)
            tz = eiem_vmd.camera_bezier(i1, 2, phase)
            tr = eiem_vmd.camera_bezier(i1, 3, phase)
            td = eiem_vmd.camera_bezier(i1, 4, phase)
            tf = eiem_vmd.camera_bezier(i1, 5, phase)
            pos = (p0[0] + (p1[0] - p0[0]) * tx,
                   p0[1] + (p1[1] - p0[1]) * ty,
                   p0[2] + (p1[2] - p0[2]) * tz)
            rot = (r0[0] + (r1[0] - r0[0]) * tr,
                   r0[1] + (r1[1] - r0[1]) * tr,
                   r0[2] + (r1[2] - r0[2]) * tr)
            d = d0 + (d1 - d0) * td
            fov = float(fov0) + (float(fov1) - float(fov0)) * tf
    # Match eiem_vmd_retarget._position((x, y, z)) == Vector((x, z, y)) in Blender Z-up space.
    target = Vector((pos[0] * scale, pos[2] * scale, pos[1] * scale))
    orbit = Euler((rot[0], rot[2], rot[1]), 'YXZ').to_matrix()
    eye = target + orbit @ Vector((0.0, d * scale, 0.0))
    orientation = (orbit @ Euler((math.pi * 0.5, 0.0, 0.0), 'XYZ').to_matrix()).to_quaternion()
    orientation.normalize()
    return eye, orientation, max(1.0, min(179.0, float(fov))), is_cut


def _fov_to_lens(fov_deg, sensor_height=24.0):
    half_rad = math.radians(max(1.0, min(179.0, float(fov_deg)))) * 0.5
    return sensor_height / (2.0 * math.tan(half_rad))


def import_camera(context, model, filepath, *, factor=0.0, start=0, end=-1, rate=60,
                  rig=None, group_identity='', space='stage', height_ref=0.0):
    """Import a VMD camera track onto a Blender Camera with hard-cut CONSTANT keys."""
    if rate not in (30, 60) or not math.isfinite(factor) or factor < 0 or start < 0 or end < -1:
        raise ValueError('VMD 相机采样率、位移比例或帧范围无效')
    motion = eiem_vmd.read(filepath)
    if not motion.camera:
        raise ValueError('所选 VMD 文件不包含相机轨道')
    track = motion.camera
    last = track.frames[-1]
    end = last if end == -1 else min(end, last)
    if end < start:
        raise ValueError('起始帧超出 VMD 相机轨道范围')

    if rig is None:
        try:
            rig = eiem_animation.target_armature(context)
        except ValueError:
            rig = None
    scale = factor
    if not scale:
        if rig is not None and (bones := eiem_vmd_retarget.source_bones(rig)):
            scale = eiem_vmd_retarget.distance_scale(bones)
        else:
            scale = 0.08  # Standard MMD 1 unit ~= 0.08 m

    scene = context.scene
    fps = scene.render.fps / scene.render.fps_base

    def scene_frame(f):
        return 1.0 + (f - start) * fps / 30.0

    # Sample at every VMD frame in [start, end] so Bezier easing and 1-frame cuts stay exact.
    vmd_frames = list(range(int(start), int(end) + 1))
    if len(vmd_frames) < 2:
        vmd_frames = [int(start), int(start) + 1]
    cut_vmd_frames = set(eiem_vmd.camera_cuts(track))

    locations, rotations, lenses, cut_indices = [], [], [], []
    anchor_matrix = rig.matrix_world.copy() if rig is not None else Matrix.Identity(4)
    anchor_rot = anchor_matrix.to_quaternion()
    prev_q = None
    for idx, vf in enumerate(vmd_frames):
        eye_local, q_local, fov_deg, _ = sample_vmd_camera_frame(track, vf, scale)
        eye_world = anchor_matrix @ eye_local
        q_world = (anchor_rot @ q_local).normalized()
        is_cut = vf in cut_vmd_frames
        if is_cut:
            cut_indices.append(idx)
        # Keep hemisphere continuity except across hard cuts.
        if prev_q is not None and not (idx > 0 and (idx - 1) in set(cut_indices)) and prev_q.dot(q_world) < 0:
            q_world.negate()
        prev_q = q_world.copy()
        locations.append(eye_world)
        rotations.append(q_world)
        lenses.append(_fov_to_lens(fov_deg, 24.0))

    scene_frames = [scene_frame(vf) for vf in vmd_frames]
    stem = Path(filepath).stem
    cam_data = bpy.data.cameras.new('VMD_Camera_' + stem)
    cam_data.sensor_fit = 'VERTICAL'
    cam_data.sensor_height = 24.0
    cam_data.lens = lenses[0]
    cam_data.clip_start = 0.05
    cam_obj = bpy.data.objects.new('VMD_Camera_' + stem, cam_data)
    cam_obj.rotation_mode = 'QUATERNION'
    cam_obj.location = locations[0]
    cam_obj.rotation_quaternion = rotations[0]
    context.collection.objects.link(cam_obj)

    action = bpy.data.actions.new('VMD_Cam_' + stem)
    action.use_fake_user = True
    action['eiem_vmd_camera_cuts'] = list(cut_indices)
    try:
        strip = action.layers.new('VMD Camera').strips.new(type='KEYFRAME')
        obj_slot = action.slots.new(id_type='OBJECT', name=cam_obj.name)
        obj_curves = strip.channelbag(obj_slot, ensure=True).fcurves
        for axis in range(3):
            _write_curve(obj_curves, 'location', axis, scene_frames,
                         [v[axis] for v in locations], 'VMD Camera', cut_indices)
        for comp in range(4):
            _write_curve(obj_curves, 'rotation_quaternion', comp, scene_frames,
                         [q[comp] for q in rotations], 'VMD Camera', cut_indices)
        cam_slot = action.slots.new(id_type='CAMERA', name=cam_data.name)
        cam_curves = strip.channelbag(cam_slot, ensure=True).fcurves
        _write_curve(cam_curves, 'lens', 0, scene_frames, lenses, 'VMD Camera', cut_indices)

        cam_obj.animation_data_create()
        cam_obj.animation_data.action = action
        cam_obj.animation_data.action_slot = obj_slot
        cam_data.animation_data_create()
        cam_data.animation_data.action = action
        cam_data.animation_data.action_slot = cam_slot

        descriptor = (SimpleNamespace(action=action, slot_handle=obj_slot.handle),
                      ['Transform'], scene_frames[0], scene_frames[-1])
        plan = [dict(owner=cam_obj, kind='BONE', descriptor=descriptor, new_channels=['Transform'],
                     action=action, start=scene_frames[0], end=scene_frames[-1])]
        if group_identity:
            existing = next((c for c in model.all_groups() if c.identity == group_identity), None)
            if existing is None:
                raise ValueError('目标动画组不存在：' + group_identity)
            model.apply_channel_plan(plan, group_identity, model.group_settings(existing))
            clip = existing
        else:
            clip = model.create_action_from_plan(plan, sample_rate=rate,
                                                 frame_range=(scene_frames[0], scene_frames[-1]))
        member = model.bone_member_clip(clip.identity, cam_obj)
        member.camera_space = space if space in ('stage', 'actor') else 'stage'
        member.camera_height_ref = max(0.0, float(height_ref))
        member.camera_data_slot_handle = cam_slot.handle
        model.set_active_group(context, clip.identity)
    except Exception:
        bpy.data.actions.remove(action)
        bpy.data.objects.remove(cam_obj, do_unlink=True)
        bpy.data.cameras.remove(cam_data)
        raise
    return dict(action=action, camera=cam_obj, group=clip.identity,
                keyframes=len(track.frames), cuts=len(cut_indices), scale=scale)


def batch_retarget_vmd(context, model, filepath, rigs, *, avatar_path='', face_map_path='',
                       factor=0.0, in_place=True, bake_ik=True, start=0, end=-1, rate=60,
                       compensation=None, compensation_by_rig=None):
    """Retarget a single VMD onto multiple armatures (e.g. Girl/Loli/Lady/Male) in one pass."""
    targets = [r for r in rigs if r is not None and r.type == 'ARMATURE' and not r.library and not r.data.library]
    if not targets:
        raise ValueError('请至少选中一个本地 EFF 游戏骨架对象（可多选不同体型骨架批量重定向）')
    results = []
    comp_map = compensation_by_rig or {}
    for rig in targets:
        rig_comp = comp_map.get(rig.name, compensation)
        res = import_motion(
            context, model, filepath,
            avatar_path=avatar_path, face_map_path=face_map_path,
            factor=factor, in_place=in_place, bake_ik=bake_ik,
            use_shape_keys=False, start=start, end=end, rate=rate,
            rig=rig, compensation=rig_comp, name_suffix=rig.name)
        res['rig'] = rig
        results.append(res)
    return results


def _action_bone_fcurves(action):
    """Collect bone fcurves keyed by (bone_name, prop_name) -> {index: fcurve}."""
    by_bone = {}
    for layer in action.layers:
        for strip in layer.strips:
            if not hasattr(strip, 'channelbags'):
                continue
            for bag in strip.channelbags:
                for fc in bag.fcurves:
                    dp = fc.data_path
                    if not dp.startswith('pose.bones["'):
                        continue
                    end_quote = dp.find('"].', 12)
                    if end_quote < 0:
                        continue
                    bone_name = dp[12:end_quote]
                    prop = dp[end_quote + 3:]
                    if prop not in ('location', 'rotation_quaternion', 'rotation_euler', 'scale'):
                        continue
                    by_bone.setdefault(bone_name, {}).setdefault(prop, {})[fc.array_index] = fc
    return by_bone


def _eval_vec(curves_by_idx, frame, default):
    return [curves_by_idx[i].evaluate(frame) if i in curves_by_idx else default[i]
            for i in range(len(default))]


def _eval_quat(props_map, frame, rot_mode='QUATERNION'):
    if 'rotation_quaternion' in props_map:
        w, x, y, z = _eval_vec(props_map['rotation_quaternion'], frame, (1.0, 0.0, 0.0, 0.0))
        q = Quaternion((w, x, y, z))
        return q.normalized() if q.magnitude > 1e-8 else Quaternion()
    if 'rotation_euler' in props_map:
        rx, ry, rz = _eval_vec(props_map['rotation_euler'], frame, (0.0, 0.0, 0.0))
        mode = rot_mode if rot_mode not in ('QUATERNION', 'AXIS_ANGLE') else 'XYZ'
        return Euler((rx, ry, rz), mode).to_quaternion().normalized()
    return Quaternion()


def extract_overlay_action(base_action, edited_action, rig, *, name='',
                           rot_threshold_deg=0.5, pos_threshold=1e-4, scale_threshold=1e-4,
                           frame_start=None, frame_end=None):
    """Diff an anti-clipping edited Action against its base Action and emit a minimal partial-bone overlay Action."""
    if base_action is None or edited_action is None:
        raise ValueError('基础 Action 与修正后 Action 均不能为空')
    if rig is None or rig.type != 'ARMATURE':
        raise ValueError('提取防穿模局部覆盖需要选中对应的骨架对象')
    base_map = _action_bone_fcurves(base_action)
    edit_map = _action_bone_fcurves(edited_action)
    if not edit_map:
        raise ValueError('修正后 Action 不包含任何骨骼曲线')

    all_frames = []
    for mapping in (base_map, edit_map):
        for props in mapping.values():
            for idx_map in props.values():
                for fc in idx_map.values():
                    for kp in fc.keyframe_points:
                        all_frames.append(kp.co.x)
    if not all_frames:
        raise ValueError('源 Action 没有关键帧')
    f0 = int(math.floor(min(all_frames))) if frame_start is None else int(frame_start)
    f1 = int(math.ceil(max(all_frames))) if frame_end is None else int(frame_end)
    if f1 < f0:
        raise ValueError('帧范围无效')
    sample_frames = list(range(f0, f1 + 1))

    rot_rad_thresh = math.radians(max(0.0, float(rot_threshold_deg)))
    changed_samples = {}
    for bone_name, edit_props in sorted(edit_map.items()):
        if bone_name not in rig.pose.bones:
            continue
        base_props = base_map.get(bone_name, {})
        rot_mode = rig.pose.bones[bone_name].rotation_mode
        max_rot = 0.0
        max_pos = 0.0
        max_scl = 0.0
        rows = []
        for fr in sample_frames:
            e_loc = Vector(_eval_vec(edit_props.get('location', {}), fr, (0.0, 0.0, 0.0)))
            b_loc = Vector(_eval_vec(base_props.get('location', {}), fr, (0.0, 0.0, 0.0)))
            e_q = _eval_quat(edit_props, fr, rot_mode)
            b_q = _eval_quat(base_props, fr, rot_mode)
            e_scl = Vector(_eval_vec(edit_props.get('scale', {}), fr, (1.0, 1.0, 1.0)))
            b_scl = Vector(_eval_vec(base_props.get('scale', {}), fr, (1.0, 1.0, 1.0)))
            dot = min(1.0, abs(b_q.dot(e_q)))
            angle = 2.0 * math.acos(dot)
            max_rot = max(max_rot, angle)
            max_pos = max(max_pos, (e_loc - b_loc).length)
            max_scl = max(max_scl, (e_scl - b_scl).length)
            rows.append((e_loc, e_q, e_scl))
        if max_rot >= rot_rad_thresh or max_pos >= pos_threshold or max_scl >= scale_threshold:
            changed_samples[bone_name] = rows

    if not changed_samples:
        raise ValueError('未检测到超出阈值的骨骼差异（可尝试调小角度/位移阈值）')

    overlay_name = name.strip() if name else f'Overlay_{edited_action.name}'
    overlay = bpy.data.actions.new(overlay_name)
    overlay.use_fake_user = True
    overlay['eiem_overlay_base'] = base_action.name
    overlay['eiem_overlay_edited'] = edited_action.name
    strip = overlay.layers.new('Overlay').strips.new(type='KEYFRAME')
    slot = overlay.slots.new(id_type='OBJECT', name=rig.name)
    curves = strip.channelbag(slot, ensure=True).fcurves
    _write_pose(curves, rig, [float(fr) for fr in sample_frames], changed_samples, {})
    return dict(action=overlay, slot=slot, bones=sorted(changed_samples),
                frames=(f0, f1), total_checked=len(edit_map))


class EFF_OT_batch_retarget_vmd(ImportHelper, bpy.types.Operator):
    bl_idname = 'eiem.batch_retarget_vmd'
    bl_label = '批量多体型导入 VMD'
    bl_options = {'UNDO', 'INTERNAL'}
    filename_ext = '.vmd'
    filter_glob: StringProperty(default='*.vmd', options={'HIDDEN'})
    arm_abduct_deg: bpy.props.FloatProperty(
        name='手臂外展防穿模（度）', default=0.0, min=-30.0, max=45.0,
        description='正值向外张开上臂，减少手臂穿入胸口/裙摆')
    clavicle_spread_deg: bpy.props.FloatProperty(
        name='锁骨外展补偿（度）', default=0.0, min=-20.0, max=30.0,
        description='正值轻微抬展锁骨，适配宽肩/窄肩体型差异')
    hip_z_offset: bpy.props.FloatProperty(
        name='骨盆高度偏移（米）', default=0.0, min=-0.5, max=0.5,
        description='全局根骨高度补偿（正值抬高、负值降低）')
    foot_ground_clamp: BoolProperty(
        name='脚底贴地防穿地', default=True,
        description='当脚踝/脚尖低于静止地面高度时自动抬升根骨，防止穿入地面')
    in_place: BoolProperty(name='原地播放', default=True)
    bake_ik: BoolProperty(name='转换 VMD 脚部 IK', default=True)
    start_frame: IntProperty(name='VMD 起始帧', default=0, min=0)
    end_frame: IntProperty(name='VMD 结束帧', default=-1, min=-1)
    sample_rate: EnumProperty(name='游戏导出采样率', items=(('30', '30 fps', ''), ('60', '60 fps', '')), default='60')

    @classmethod
    def poll(cls, context):
        return any(obj.type == 'ARMATURE' and not obj.library and not obj.data.library and
                   eiem_vmd_retarget.source_bones(obj) for obj in context.selected_objects)

    def draw(self, _context):
        layout = self.layout
        for field in ('arm_abduct_deg', 'clavicle_spread_deg', 'hip_z_offset', 'foot_ground_clamp',
                      'in_place', 'bake_ik', 'start_frame', 'end_frame', 'sample_rate'):
            layout.prop(self, field)

    def execute(self, context):
        if self.model.EFF_OT_animation_preview._saved:
            self.report({'ERROR'}, '请先停止正在播放的 EFF 预览')
            return {'CANCELLED'}
        try:
            rigs = [obj for obj in context.selected_objects
                    if obj.type == 'ARMATURE' and not obj.library and not obj.data.library]
            comp = eiem_vmd_retarget.RetargetCompensation(
                arm_abduct_deg=self.arm_abduct_deg,
                clavicle_spread_deg=self.clavicle_spread_deg,
                hip_z_offset=self.hip_z_offset,
                foot_ground_clamp=self.foot_ground_clamp)
            results = batch_retarget_vmd(
                context, self.model, self.filepath, rigs,
                in_place=self.in_place, bake_ik=self.bake_ik,
                start=self.start_frame, end=self.end_frame,
                rate=int(self.sample_rate), compensation=comp)
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RuntimeError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        self.report({'INFO'}, f'已为 {len(results)} 个体型骨架批量生成独立 VMD 动画组')
        return {'FINISHED'}


class EFF_OT_extract_overlay_action(bpy.types.Operator):
    bl_idname = 'eiem.extract_overlay_action'
    bl_label = '提取防穿模局部覆盖'
    bl_options = {'UNDO', 'INTERNAL'}
    base_action: StringProperty(name='基础 Action', description='重定向得到的原始基础动作')
    edited_action: StringProperty(name='修正后 Action', description='手动修正穿模后的动作')
    rot_threshold_deg: bpy.props.FloatProperty(
        name='旋转差异阈值（度）', default=0.5, min=0.01, max=30.0,
        description='仅导出最大旋转差异超过该阈值的骨骼')
    pos_threshold: bpy.props.FloatProperty(
        name='位移差异阈值（米）', default=0.0005, min=0.0, max=0.1)
    add_to_eff: BoolProperty(name='自动加入 EFF 动画组', default=True)

    @classmethod
    def poll(cls, context):
        try:
            rig = eiem_animation.target_armature(context)
            return rig is not None and rig.type == 'ARMATURE' and not rig.library and not rig.data.library
        except ValueError:
            return False

    def invoke(self, context, _event):
        return context.window_manager.invoke_props_dialog(self, title='提取 StageRule 防穿模局部覆盖 Action')

    def draw(self, _context):
        layout = self.layout
        layout.prop_search(self, 'base_action', bpy.data, 'actions')
        layout.prop_search(self, 'edited_action', bpy.data, 'actions')
        layout.prop(self, 'rot_threshold_deg')
        layout.prop(self, 'pos_threshold')
        layout.prop(self, 'add_to_eff')

    def execute(self, context):
        try:
            rig = eiem_animation.target_armature(context)
            base = bpy.data.actions.get(self.base_action)
            edited = bpy.data.actions.get(self.edited_action)
            result = extract_overlay_action(
                base, edited, rig,
                rot_threshold_deg=self.rot_threshold_deg,
                pos_threshold=self.pos_threshold)
            if self.add_to_eff:
                overlay = result['action']
                slot = result['slot']
                f0, f1 = result['frames']
                descriptor = (SimpleNamespace(action=overlay, slot_handle=slot.handle),
                              result['bones'], float(f0), float(f1))
                plan = [dict(owner=rig, kind='BONE', descriptor=descriptor, new_channels=result['bones'],
                             action=overlay, start=float(f0), end=float(f1))]
                clip = self.model.create_action_from_plan(plan, sample_rate=60, frame_range=(float(f0), float(f1)))
                member = self.model.bone_member_clip(clip.identity, rig)
                member.game_clock = True
                self.model.set_active_group(context, clip.identity)
        except (ValueError, KeyError, TypeError, RuntimeError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        self.report({'INFO'}, f"已提取局部覆盖 Action「{result['action'].name}」：{len(result['bones'])}/{result['total_checked']} 根修正骨骼")
        return {'FINISHED'}


class EFF_OT_import_vmd_camera(ImportHelper, bpy.types.Operator):
    bl_idname = 'eiem.import_vmd_camera'
    bl_label = '导入 VMD 镜头'
    bl_options = {'UNDO', 'INTERNAL'}
    filename_ext = '.vmd'
    filter_glob: StringProperty(default='*.vmd', options={'HIDDEN'})
    attach_active_group: BoolProperty(name='合入当前动画组', default=True,
                                      description='勾选则将镜头轨道合并进当前选中的 EFF 动画组，否则新建独立镜头动画组')
    camera_space: EnumProperty(name='镜头空间', items=(
        ('stage', '舞台空间（锁定起点）', '在播放起始瞬间锁定角色锚点，类似 MMD 舞台镜头'),
        ('actor', '跟随角色（实时锚点）', '每帧跟随角色实时位置与朝向')), default='stage')
    height_ref: bpy.props.FloatProperty(name='参考身高（米）', default=0.0, min=0.0, soft_max=2.5,
                                        description='0 为不缩放；填标准角色眼高/头高（如 1.60）可按不同体型自动缩放镜头距离')
    distance_scale: bpy.props.FloatProperty(name='VMD 位移比例', default=0.0, min=0.0, soft_max=1.0,
                                            description='0 自动按当前骨架腿长或默认 0.08 换算')
    start_frame: IntProperty(name='VMD 起始帧', default=0, min=0)
    end_frame: IntProperty(name='VMD 结束帧', default=-1, min=-1, description='-1 使用镜头末帧')
    sample_rate: EnumProperty(name='游戏导出采样率', items=(('30', '30 fps', ''), ('60', '60 fps', '')), default='60')

    def draw(self, _context):
        layout = self.layout
        for field in ('attach_active_group', 'camera_space', 'height_ref',
                      'distance_scale', 'start_frame', 'end_frame', 'sample_rate'):
            layout.prop(self, field)

    def execute(self, context):
        if self.model.EFF_OT_animation_preview._saved:
            self.report({'ERROR'}, '请先停止正在播放的 EFF 预览')
            return {'CANCELLED'}
        try:
            target_group = ''
            if self.attach_active_group:
                active = self.model.active_clip(context)
                if active is not None:
                    target_group = active.identity
            result = import_camera(
                context, self.model, self.filepath,
                factor=self.distance_scale, start=self.start_frame, end=self.end_frame,
                rate=int(self.sample_rate), group_identity=target_group,
                space=self.camera_space, height_ref=self.height_ref)
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RuntimeError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        self.report({'INFO'}, '已导入 VMD 镜头：{} 个关键帧，{} 处硬切（比例 {:.4f}）'.format(
            result['keyframes'], result['cuts'], result['scale']))
        return {'FINISHED'}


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
