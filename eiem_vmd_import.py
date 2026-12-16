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
    from . import eiem_animation, eiem_pmx_skeleton, eiem_vmd, eiem_vmd_face, eiem_vmd_retarget
else:
    import eiem_animation
    import eiem_pmx_skeleton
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
                  rig=None, compensation=None, name_suffix='', source_pmx=None, partner_context=None):
    if rig is None:
        rig = eiem_animation.target_armature(context)
    if rig.library or rig.data.library:
        raise ValueError('请先把链接骨架转成本地对象')
    if rate not in (30, 60) or not math.isfinite(factor) or factor < 0 or start < 0 or end < -1:
        raise ValueError('VMD 采样率、位移比例或帧范围无效')
    if isinstance(source_pmx, (str, Path)):
        source_pmx = eiem_pmx_skeleton.read_pmx_skeleton(source_pmx)
    motion = eiem_vmd.read(filepath)
    bones = eiem_vmd_retarget.source_bones(rig)
    if not bones:
        raise ValueError('请选择 EFF 导入的游戏骨架或绑定该骨架的网格')
    bake_arm_ik = compensation.bake_arm_ik if compensation is not None else True
    body = eiem_vmd_retarget.body_plan(motion, bones, bake_ik, bake_arm_ik=bake_arm_ik,
                                      source_pmx=source_pmx)
    native_controls, mapped_face = eiem_vmd_face.map_vmd_morphs(
        motion.morphs, avatar_path=avatar_path, map_path=face_map_path)
    remaining_morphs = motion.morphs.keys() - mapped_face
    shapes = _selected_shape_keys(context, rig, remaining_morphs) if use_shape_keys else {}
    mapped_shapes = {name for _, tracks in shapes.values() for name in tracks.values()}
    has_eye_gaze = any(eb in motion.bones for eb in ('両目', '左目', '右目'))
    if not (body.used or mapped_shapes or mapped_face or has_eye_gaze):
        raise ValueError('没有可映射的角色轨道。可为其他表情启用所选网格的同名形态键。')

    toggles = [motion.ik[key] for name, _, toe, _ in body.legs
               for key in (name, toe) if key in motion.ik]
    if body.arm_iks:
        toggles.extend(motion.ik[k] for k in body.arm_iks.values() if k in motion.ik)
    channels = ([motion.bones[name] for name in body.used if name in motion.bones] +
                [motion.bones[name] for name in ('両目', '左目', '右目') if name in motion.bones] +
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
        switch_chains = [((name, toe), chain[:3]) for name, _, toe, chain in body.legs]
        switch_chains.extend(
            ((name,), tuple(bones.get(f'Bip001_{side}_{joint}')
                            for joint in ('UpperArm', 'Forearm', 'Hand')))
            for side, name in body.arm_iks.items())
        for names, chain in switch_chains:
            edges = {frame for key in names if key in motion.ik
                     for frame in _toggle_edges(motion.ik[key], start, end)}
            edge_samples = edges | {frame - .01 for frame in edges}
            samples.update(edge_samples)
            for bone in chain:
                if bone is not None:
                    protected.setdefault(bone.name, set()).update(edge_samples)
    source_frames = sorted(samples)
    frames = [scene_frame(frame) for frame in source_frames]
    protected_indices = {name: {i for i, frame in enumerate(source_frames) if frame in edges}
                         for name, edges in protected.items()}
    poses = eiem_vmd_retarget.sample_body(
        motion, body, bones, source_frames,
        factor or eiem_vmd_retarget.distance_scale(bones, source_pmx=source_pmx),
        in_place, eiem_vmd.bezier, compensation=compensation,
        source_pmx=source_pmx, partner_context=partner_context)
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

        has_eye_gaze = any(eb in motion.bones for eb in ('両目', '左目', '右目'))
        if poses or native_controls or has_eye_gaze:
            face_frames = []
            norm_face = {}
            if native_controls or has_eye_gaze:
                # Sample all native facial controls + eye gaze on the unified frame union, normalize
                # mutually exclusive additive groups (mouth/eye/brow sum <= 1.0), then sparsify cleanly.
                # Envelope crossings preserve opposing morphs. Half-frame samples
                # also capture nonlinear normalization at the export reference rate.
                face_frames = sorted({start, end} |
                    {start + i * .5 for i in range(2 * (end - start) + 1)} |
                    {frame for tracks in native_controls.values()
                     for frame, _ in _weight_points(tracks, start, end, 0.0, 1.0)})
                raw_face = {}
                for name, tracks in native_controls.items():
                    weighted = [(item if isinstance(item, tuple) else (item, 1.0)) for item in tracks]
                    raw_face[name] = [
                        min(1.0, max(0.0, max((tr.weight(fr) * sc for tr, sc in weighted), default=0.0)))
                        for fr in face_frames
                    ]
                if has_eye_gaze:
                    gaze_tracks = eiem_vmd_face.sample_eye_gaze_tracks(
                        motion.bones, face_frames, interp=eiem_vmd.bezier, avatar_path=avatar_path,
                    )
                    for g_name, g_vals in gaze_tracks.items():
                        if g_name in raw_face:
                            raw_face[g_name] = [max(a, b) for a, b in zip(raw_face[g_name], g_vals)]
                        else:
                            raw_face[g_name] = g_vals
                norm_face = eiem_vmd_face.normalize_face_tracks(
                    raw_face, avatar_controls=eiem_vmd_face.avatar_control_names(avatar_path),
                )
            curves = channel_bag(rig, 'BONE', 'OBJECT', [*poses, *norm_face])
            _write_pose(curves, rig, frames, poses, protected_indices)
            if norm_face:
                for name, values in norm_face.items():
                    key = eiem_vmd_face.CONTROL_PREFIX + name
                    if key not in rig:
                        eiem_vmd_face.ensure_property(rig, name)
                        created_properties.append(key)
                    idxs = _sparse_indices(face_frames, values, lambda a, b, v, t: abs(a + (b - a) * t - v), 1e-5)
                    _write_curve(curves, eiem_vmd_face.control_path(name), 0,
                                 [scene_frame(face_frames[i]) for i in idxs],
                                 [values[i] for i in idxs], '游戏表情')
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
            if poses or native_controls or has_eye_gaze:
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
        is_cut = eiem_vmd.is_camera_hard_cut(values[idx - 1], values[idx], f1 - f0)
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


def build_vmd_camera_curve_clip(filepath, clip_id, label='', *, scale=0.08, start=0, end=-1,
                                space='stage', height_ref=0.0, height_scale_mode='uniform',
                                loop=False, autoplay=False, key='',
                                shift_blender=(0.0, 0.0, 0.0)):
    """Build a native lossless EFF_CAMERA_VMD_CURVES/1 dict preserving 100% of VMD keyframes,
    polar orbit, 6-channel cubic Bezier curves, and true 1-frame hard cuts for exact runtime evaluation!"""
    motion = eiem_vmd.read(filepath)
    if not motion.camera:
        raise ValueError('所选 VMD 文件不包含相机轨道：' + str(filepath))
    track = motion.camera
    last = track.frames[-1]
    end_f = int(last) if end == -1 else int(end)
    start_f = int(start)
    if end_f < start_f:
        raise ValueError('起始帧超出 VMD 相机轨道范围')
    # Convert optional Blender Z-up shift (dx_b, dy_b, dz_b) in meters into VMD target units:
    # Blender target = (pos_x * s, pos_z * s, pos_y * s) -> dpos = (dx_b/s, dz_b/s, dy_b/s).
    inv_s = (1.0 / float(scale)) if abs(float(scale)) > 1e-6 else 0.0
    dpx = float(shift_blender[0]) * inv_s
    dpy = float(shift_blender[2]) * inv_s
    dpz = float(shift_blender[1]) * inv_s
    # Collect keyframes in [start_f, end_f] plus immediate bracketing keys if start_f > track.frames[0]
    from bisect import bisect_right
    frames = track.frames
    values = track.values
    i_first = max(0, min(len(frames) - 1, bisect_right(frames, start_f) - 1))
    i_last = min(len(frames) - 1, bisect_right(frames, end_f))
    if i_last < i_first:
        i_last = i_first
    keys = []
    for idx in range(i_first, i_last + 1):
        vf = frames[idx]
        d, pos, rot, interp, fov, ortho = values[idx]
        cut_next = (idx + 1 <= i_last) and eiem_vmd.is_camera_hard_cut(
            values[idx], values[idx + 1], frames[idx + 1] - vf
        )
        flags = (1 if ortho else 0) | (2 if cut_next else 0)
        bz = bytes(min(127, max(0, int(b))) for b in interp[:24])
        if len(bz) < 24:
            bz = bz + bytes([20, 107, 20, 107] * 6)[len(bz):]
        keys.append(dict(
            frame=float(vf),
            target=(float(pos[0]) + dpx, float(pos[1]) + dpy, float(pos[2]) + dpz),
            rot=(float(rot[0]), float(rot[1]), float(rot[2])),
            distance=float(d),
            fov=max(1.0, min(179.0, float(fov))),
            bezier=bz,
            flags=int(flags),
        ))
    duration = max(1.0 / 30.0, (end_f - start_f) / 30.0)
    return dict(
        id=clip_id,
        label=label or clip_id,
        key=key,
        duration=duration,
        speed=1.0,
        loop=bool(loop),
        autoplay=bool(autoplay),
        sample_rate=60,
        space=space,
        height_ref=float(height_ref),
        height_scale_mode=height_scale_mode,
        curve=dict(
            fps=30.0,
            scale=float(scale),
            start_frame=float(start_f),
            end_frame=float(end_f),
            keys=keys,
        ),
    )


STANDARD_TDA_HEAD_HEIGHT_MMD = 15.255


def estimate_source_head_height(source_pmx=None, scale=0.08):
    """Estimate reference head height in meters for camera.height_ref (source_head_y * scale)."""
    if isinstance(source_pmx, (str, Path)) and str(source_pmx).strip():
        source_pmx = eiem_pmx_skeleton.read_pmx_skeleton(source_pmx)
    head_mmd = STANDARD_TDA_HEAD_HEIGHT_MMD
    if source_pmx is not None:
        idx = source_pmx.by_name.get('頭')
        if idx is not None and 0 <= idx < len(source_pmx.bones):
            z = float(source_pmx.bones[idx].pos.z)
            if math.isfinite(z) and z > 1.0:
                head_mmd = z
    return round(max(0.1, head_mmd * float(scale)), 4)


def import_camera(context, model, filepath, *, factor=0.0, start=0, end=-1, rate=60,
                  rig=None, group_identity='', space='stage', height_ref=0.0,
                  height_scale_mode='uniform', use_vmd_curve=False, auto_height_ref=False,
                  source_pmx=None):
    """Import a VMD camera track onto a Blender Camera with hard-cut CONSTANT keys
    and optional lossless EFF_CAMERA_VMD_CURVES/1 export metadata."""
    if rate not in (30, 60) or not math.isfinite(factor) or factor < 0 or start < 0 or end < -1:
        raise ValueError('VMD 相机采样率、位移比例或帧范围无效')
    if isinstance(source_pmx, (str, Path)):
        source_pmx = eiem_pmx_skeleton.read_pmx_skeleton(source_pmx) if str(source_pmx).strip() else None
    motion = eiem_vmd.read(filepath)
    if not motion.camera:
        raise ValueError('所选 VMD 文件不包含相机轨道')
    track = motion.camera
    last = track.frames[-1]
    end = last if end == -1 else int(end)
    if end < start:
        raise ValueError('起始帧超出 VMD 相机轨道范围')

    if rig is None:
        try:
            rig = eiem_animation.target_armature(context)
        except ValueError:
            rig = None
    scale = factor
    if not scale:
        if use_vmd_curve:
            scale = 0.08  # Standard MMD world scale; runtime scales via height_ref
        elif rig is not None and (bones := eiem_vmd_retarget.source_bones(rig)):
            scale = eiem_vmd_retarget.distance_scale(bones, source_pmx=source_pmx)
        else:
            scale = 0.08  # Standard MMD 1 unit ~= 0.08 m
    resolved_height_ref = float(height_ref)
    if resolved_height_ref <= 0.0 and auto_height_ref:
        resolved_height_ref = estimate_source_head_height(source_pmx, scale)

    scene = context.scene
    fps = scene.render.fps / scene.render.fps_base

    def scene_frame(f):
        return 1.0 + (f - start) * fps / 30.0

    # Sample at exact export rate (0.5 VMD frames when rate=60) so polar orbit & Bezier easing stay exact!
    step_div = 2 if rate == 60 else 1
    n_steps = int(end - start) * step_div
    vmd_frames = [start + i / step_div for i in range(n_steps + 1)]
    if len(vmd_frames) < 2:
        vmd_frames = [float(start), float(start) + 1.0 / step_div]
    cut_vmd_frames = set(eiem_vmd.camera_cuts(track))

    locations, rotations, lenses, cut_indices = [], [], [], []
    cut_index_set: set[int] = set()
    anchor_matrix = rig.matrix_world.copy() if rig is not None else Matrix.Identity(4)
    anchor_rot = anchor_matrix.to_quaternion()
    prev_q = None
    for idx, vf in enumerate(vmd_frames):
        eye_local, q_local, fov_deg, _ = sample_vmd_camera_frame(track, vf, scale)
        eye_world = anchor_matrix @ eye_local
        q_world = (anchor_rot @ q_local).normalized()
        # Mark the exact final sub-sample before the next integer cut destination frame as CONSTANT
        is_cut = (int(math.floor(vf)) in cut_vmd_frames) and (idx + 1 < len(vmd_frames)) and (vmd_frames[idx + 1] >= math.floor(vf) + 1.0 - 1e-6)
        if is_cut:
            cut_indices.append(idx)
            cut_index_set.add(idx)
        # Keep hemisphere continuity except across hard cuts.
        if prev_q is not None and not (idx > 0 and (idx - 1) in cut_index_set) and prev_q.dot(q_world) < 0:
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
        member.camera_height_ref = max(0.0, float(resolved_height_ref))
        member.camera_height_scale_mode = height_scale_mode if height_scale_mode in ('uniform', 'y_only') else 'uniform'
        member.camera_use_vmd_curve = bool(use_vmd_curve)
        member.camera_vmd_path = str(Path(filepath).resolve())
        member.camera_vmd_scale = float(scale)
        member.camera_vmd_start = int(start)
        member.camera_vmd_end = int(end)
        member.camera_data_slot_handle = cam_slot.handle
        model.set_active_group(context, clip.identity)
    except Exception:
        bpy.data.actions.remove(action)
        bpy.data.objects.remove(cam_obj, do_unlink=True)
        bpy.data.cameras.remove(cam_data)
        raise
    return dict(action=action, camera=cam_obj, group=clip.identity,
                keyframes=len(track.frames), cuts=len(cut_indices), scale=scale,
                height_ref=member.camera_height_ref,
                height_scale_mode=member.camera_height_scale_mode,
                use_vmd_curve=member.camera_use_vmd_curve)


def _motion_horizontal_span_m(motion, scale=0.08):
    """Estimate horizontal (X/Z in MMD) travel span of root tracks in meters for in-place auditing."""
    xs, zs = [], []
    for name in ('全ての親', 'センター'):
        tr = motion.bones.get(name)
        if tr is None:
            continue
        for pos, _rot, _interp in tr.values:
            xs.append(float(pos[0]))
            zs.append(float(pos[2]))
    if not xs:
        return 0.0
    dx = (max(xs) - min(xs)) * float(scale)
    dz = (max(zs) - min(zs)) * float(scale)
    return math.hypot(dx, dz)


def import_vmd_dance(context, model, filepath, rigs=None, *, source_pmx=None,
                     camera_filepath='', audio_filepath='', avatar_path='', face_map_path='',
                     factor=0.0, in_place=False, bake_ik=True, bake_arm_ik=True,
                     preserve_hand_contact=True, close_facing_claps=True,
                     foot_ground_clamp=False, loop=False, start=0, end=-1, rate=60,
                     camera_space='stage', camera_height_ref=0.0,
                     camera_height_scale_mode='y_only', camera_use_vmd_curve=True,
                     camera_factor=0.08, audio_volume=0.9, audio_mute_bgm=True,
                     audio_master=True):
    """One-click high-quality VMD dance importer: retargets 1..N body rigs with dance-optimal
    defaults (stage locomotion preserved, palm-slab clap anti-clipping, native face mapping),
    attaches lossless camera curve (camera.curve=1 + y_only + auto height_ref) and BGM audio,
    and emits a post-import quality audit."""
    if rigs is None:
        targets = [obj for obj in context.selected_objects
                   if obj.type == 'ARMATURE' and not obj.library and not obj.data.library
                   and eiem_vmd_retarget.source_bones(obj)]
        if not targets:
            targets = [eiem_animation.target_armature(context)]
    else:
        targets = [r for r in rigs if r is not None and r.type == 'ARMATURE'
                   and not r.library and not r.data.library and eiem_vmd_retarget.source_bones(r)]
    if not targets:
        raise ValueError('请选中至少一个本地 EFF 游戏骨架对象（可多选 Loli/Girl/Lady 骨架一次批量导入）')

    source_pmx_obj = None
    if isinstance(source_pmx, (str, Path)):
        if str(source_pmx).strip():
            source_pmx_obj = eiem_pmx_skeleton.read_pmx_skeleton(source_pmx)
    else:
        source_pmx_obj = source_pmx

    motion_peek = eiem_vmd.read(filepath)
    horiz_span = _motion_horizontal_span_m(motion_peek, factor or 0.08)

    comp = eiem_vmd_retarget.RetargetCompensation(
        foot_ground_clamp=bool(foot_ground_clamp),
        preserve_hand_contact=bool(preserve_hand_contact),
        landmark_arm_ik=bool(preserve_hand_contact),
        landmark_weight=1.0 if preserve_hand_contact else 0.0,
        bake_arm_ik=bool(bake_arm_ik),
        split_spine1=True,
        use_endfield_twist=True,
        conjugate_fingers=True,
        close_facing_claps=bool(close_facing_claps),
    )

    multi = len(targets) > 1
    results = []
    for rig in targets:
        res = import_motion(
            context, model, filepath,
            avatar_path=avatar_path, face_map_path=face_map_path,
            factor=factor, in_place=in_place, bake_ik=bake_ik,
            use_shape_keys=False, start=start, end=end, rate=rate,
            rig=rig, compensation=comp,
            name_suffix=(rig.name if multi else ''),
            source_pmx=source_pmx_obj)
        member = model.bone_member_clip(res['group'], rig)
        member.loop = bool(loop)
        res['rig'] = rig
        results.append(res)

    lead_res = results[0]
    lead_rig = lead_res['rig']
    lead_group = lead_res['group']
    lead_member = model.bone_member_clip(lead_group, lead_rig)

    cam_res = None
    if camera_filepath and str(camera_filepath).strip():
        cam_res = import_camera(
            context, model, str(camera_filepath),
            factor=float(camera_factor or 0.08), start=start, end=end, rate=rate,
            rig=lead_rig, group_identity=lead_group,
            space=camera_space, height_ref=float(camera_height_ref),
            height_scale_mode=camera_height_scale_mode,
            use_vmd_curve=bool(camera_use_vmd_curve),
            auto_height_ref=(float(camera_height_ref) <= 0.0),
            source_pmx=source_pmx_obj)
        cam_member = model.bone_member_clip(lead_group, cam_res['camera'])
        cam_member.loop = bool(loop)

    audio_attached = ''
    if audio_filepath and str(audio_filepath).strip():
        audio_path_obj = Path(str(audio_filepath))
        if not audio_path_obj.is_file():
            raise ValueError('所选伴奏音频文件不存在：' + str(audio_filepath))
        audio_attached = str(audio_path_obj.resolve())
        lead_member.audio_path = audio_attached
        lead_member.audio_volume = float(audio_volume)
        lead_member.audio_mute_bgm = bool(audio_mute_bgm)
        lead_member.audio_master = bool(audio_master)

    model.set_active_group(context, lead_group)

    warnings = []
    if source_pmx_obj is None:
        mname = (motion_peek.model or '').strip() or '未知模型'
        warnings.append(f'未指定源 PMX（VMD 模型名：{mname}），已退回 Tda 参考骨架；若肩膀/手位偏移请补填匹配 PMX')
    if in_place and horiz_span > 0.25:
        warnings.append(f'当前开启了「原地播放」，但原舞蹈含 {horiz_span:.2f}m 水平走位，可能导致队形或镜头错位')
    if lead_res['unmapped_bones']:
        warnings.append(f"略过 {len(lead_res['unmapped_bones'])} 条非标准骨骼轨道")
    if lead_res['unmapped_morphs'] and not avatar_path:
        warnings.append(f"略过 {len(lead_res['unmapped_morphs'])} 条表情轨道（填入 Avatar JSON 可自动择优映射）")

    return dict(
        groups=[r['group'] for r in results],
        results=results,
        camera=cam_res,
        audio=audio_attached,
        model_name=motion_peek.model,
        horizontal_span_m=horiz_span,
        warnings=warnings,
    )


def batch_retarget_vmd(context, model, filepath, rigs, *, avatar_path='', face_map_path='',
                       factor=0.0, in_place=True, bake_ik=True, start=0, end=-1, rate=60,
                       compensation=None, compensation_by_rig=None, source_pmx=None):
    """Retarget a single VMD onto multiple armatures (e.g. Girl/Loli/Lady/Male) in one pass."""
    targets = [r for r in rigs if r is not None and r.type == 'ARMATURE' and not r.library and not r.data.library]
    if not targets:
        raise ValueError('请至少选中一个本地 EFF 游戏骨架对象（可多选不同体型骨架批量重定向）')
    results = []
    comp_map = compensation_by_rig or {}
    if isinstance(source_pmx, (str, Path)):
        source_pmx = eiem_pmx_skeleton.read_pmx_skeleton(source_pmx)
    for rig in targets:
        rig_comp = comp_map.get(rig.name, compensation)
        res = import_motion(
            context, model, filepath,
            avatar_path=avatar_path, face_map_path=face_map_path,
            factor=factor, in_place=in_place, bake_ik=bake_ik,
            use_shape_keys=False, start=start, end=end, rate=rate,
            rig=rig, compensation=rig_comp, name_suffix=rig.name, source_pmx=source_pmx)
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
    source_pmx_path: StringProperty(name='源模型 PMX', subtype='FILE_PATH',
                                    description='使用动作原始模型的骨长、层级与 IK 定义')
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
        name='脚底贴地防穿地', default=False,
        description='当脚踝/脚尖低于静止地面高度时自动抬升根骨，防止穿入地面（平地舞需要时再开启）')
    preserve_hand_contact: BoolProperty(
        name='手部地标与合掌防穿模', default=True,
        description='使用终末地真实掌厚与地标 2-Bone Arm IK 对齐合掌与触身手位，不畸变手指')
    close_facing_claps: BoolProperty(
        name='自动闭合拍手缝隙', default=True,
        description='当双手掌心相对接近拍手时自动平滑贴合，消除短前臂/跨体型拍手悬空')
    in_place: BoolProperty(name='原地播放（舞蹈建议关闭）', default=False)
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
        for field in ('source_pmx_path', 'preserve_hand_contact', 'close_facing_claps',
                      'arm_abduct_deg', 'clavicle_spread_deg', 'hip_z_offset', 'foot_ground_clamp',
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
                foot_ground_clamp=self.foot_ground_clamp,
                preserve_hand_contact=self.preserve_hand_contact,
                landmark_arm_ik=self.preserve_hand_contact,
                landmark_weight=1.0 if self.preserve_hand_contact else 0.0,
                close_facing_claps=self.close_facing_claps)
            results = batch_retarget_vmd(
                context, self.model, self.filepath, rigs,
                in_place=self.in_place, bake_ik=self.bake_ik,
                start=self.start_frame, end=self.end_frame,
                rate=int(self.sample_rate), compensation=comp,
                source_pmx=bpy.path.abspath(self.source_pmx_path) if self.source_pmx_path else None)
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
    use_vmd_curve: BoolProperty(name='无损原版 VMD 曲线 (camera.curve=1)', default=True,
                                description='推荐开启：导出时直接保留原版 VMD 6 通道贝塞尔与 1 帧硬切，1:1 复刻原镜头')
    source_pmx_path: StringProperty(name='源模型 PMX（可选）', subtype='FILE_PATH',
                                    description='用于按真实源模型头高自动计算参考身高 height_ref')
    camera_space: EnumProperty(name='镜头空间', items=(
        ('stage', '舞台空间（锁定起点）', '在播放起始瞬间锁定角色锚点，类似 MMD 舞台镜头'),
        ('actor', '跟随角色（实时锚点）', '每帧跟随角色实时位置与朝向')), default='stage')
    height_scale_mode: EnumProperty(name='身高缩放模式', items=(
        ('y_only', '仅高度与镜距（推荐舞蹈/多人）', '缩放垂直高度与极坐标镜距，保持多人水平构图不跑偏'),
        ('uniform', '全轴等比（单人近景）', 'X/Y/Z 与镜距按身高全轴等比缩放')), default='y_only')
    auto_height_ref: BoolProperty(name='自动按源模型头高对齐（防裁头）', default=True,
                                  description='参考身高填 0 时自动按源 PMX 头高或 Tda 标准 1.2204m 填充，避免切头/看不全全身')
    height_ref: bpy.props.FloatProperty(name='参考身高（米）', default=0.0, min=0.0, soft_max=2.5,
                                        description='0 时配合自动对齐使用源模型头高（Tda 约 1.2204）；填正值则手动覆盖')
    distance_scale: bpy.props.FloatProperty(name='VMD 位移比例', default=0.08, min=0.0, soft_max=1.0,
                                            description='标准 MMD 比例为 0.08；填 0 时按当前骨架腿长换算')
    start_frame: IntProperty(name='VMD 起始帧', default=0, min=0)
    end_frame: IntProperty(name='VMD 结束帧', default=-1, min=-1, description='-1 使用镜头末帧')
    sample_rate: EnumProperty(name='游戏导出采样率', items=(('30', '30 fps', ''), ('60', '60 fps', '')), default='60')

    def draw(self, _context):
        layout = self.layout
        for field in ('attach_active_group', 'use_vmd_curve', 'source_pmx_path',
                      'camera_space', 'height_scale_mode', 'auto_height_ref', 'height_ref',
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
                space=self.camera_space, height_ref=self.height_ref,
                height_scale_mode=self.height_scale_mode,
                use_vmd_curve=self.use_vmd_curve,
                auto_height_ref=self.auto_height_ref,
                source_pmx=bpy.path.abspath(self.source_pmx_path) if self.source_pmx_path else None)
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RuntimeError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        mode_tag = '无损曲线' if result['use_vmd_curve'] else 'Blender 采样'
        self.report({'INFO'}, '已导入 VMD 镜头（{} · {}）：{} 个关键帧，{} 处硬切，参考身高 {:.4f}m'.format(
            mode_tag, result['height_scale_mode'], result['keyframes'], result['cuts'], result['height_ref']))
        return {'FINISHED'}


class EFF_OT_import_vmd_dance(ImportHelper, bpy.types.Operator):
    bl_idname = 'eiem.import_vmd_dance'
    bl_label = '一键导入 VMD 舞蹈'
    bl_options = {'UNDO', 'INTERNAL'}
    filename_ext = '.vmd'
    filter_glob: StringProperty(default='*.vmd', options={'HIDDEN'})
    source_pmx_path: StringProperty(name='源模型 PMX（强烈推荐）', subtype='FILE_PATH',
                                    description='匹配动作源模型骨长、层级、付与親与手臂/腿部 IK（不填则退回 Tda）')
    camera_vmd_path: StringProperty(name='镜头 VMD（可选）', subtype='FILE_PATH',
                                    description='可选：同时导入并合并到动画组，默认启用 camera.curve=1 无损曲线 + y_only 防裁头')
    audio_path: StringProperty(name='伴奏音频 WAV/MP3（可选）', subtype='FILE_PATH',
                               description='可选：推荐无压缩 WAV，自动开启静音游戏 BGM 与音频主时钟锁定')
    avatar_path: StringProperty(name='表情 Avatar JSON（可选）', subtype='FILE_PATH',
                                description='可选：自动过滤终末地 0 骨骼空表情控制器并启用 Blender 表情预览')
    in_place: BoolProperty(name='原地播放（舞蹈默认关）', default=False,
                           description='舞蹈建议保持关闭以保留舞台走位与多人队形')
    bake_ik: BoolProperty(name='转换腿部与手臂 IK', default=True)
    preserve_hand_contact: BoolProperty(name='手部地标与合掌防穿模', default=True,
                                        description='自动适配 Loli/Girl/Lady 臂长比例与掌面厚度，避免合掌穿模与手指畸变')
    close_facing_claps: BoolProperty(name='自动闭合拍手缝隙', default=True)
    foot_ground_clamp: BoolProperty(name='脚底贴地防穿地', default=False,
                                    description='仅平地舞出现鞋底轻微穿地时开启；含跳跃/托举/躺姿建议关闭')
    camera_use_vmd_curve: BoolProperty(name='镜头无损曲线 (camera.curve=1)', default=True)
    camera_height_scale_mode: EnumProperty(name='镜头身高缩放', items=(
        ('y_only', '仅高度与镜距（推荐）', '按身高缩放垂直高度与极坐标镜距，保持多人水平构图不跑偏'),
        ('uniform', '全轴等比（单人近景）', 'X/Y/Z 与镜距按身高全轴等比缩放')), default='y_only')
    camera_height_ref: bpy.props.FloatProperty(name='镜头参考身高（0=自动）', default=0.0, min=0.0, soft_max=2.5,
                                               description='0 自动按源 PMX 头高×0.08 或 Tda 标准 1.2204m 计算')
    loop: BoolProperty(name='循环播放（整曲建议关）', default=False)
    sample_rate: EnumProperty(name='游戏导出采样率', items=(('30', '30 fps', ''), ('60', '60 fps', '')), default='60')

    @classmethod
    def poll(cls, context):
        if any(obj.type == 'ARMATURE' and not obj.library and not obj.data.library and
               eiem_vmd_retarget.source_bones(obj) for obj in context.selected_objects):
            return True
        try:
            return bool(eiem_vmd_retarget.source_bones(eiem_animation.target_armature(context)))
        except ValueError:
            return False

    def draw(self, _context):
        layout = self.layout
        box = layout.box()
        box.label(text='1. 配套素材（同一步一键挂载）', icon='FILE_FOLDER')
        for field in ('source_pmx_path', 'camera_vmd_path', 'audio_path', 'avatar_path'):
            box.prop(self, field)
        box2 = layout.box()
        box2.label(text='2. 舞蹈防坑预设', icon='ARMATURE_DATA')
        for field in ('in_place', 'bake_ik', 'preserve_hand_contact', 'close_facing_claps',
                      'foot_ground_clamp', 'loop', 'sample_rate'):
            box2.prop(self, field)
        if self.camera_vmd_path.strip():
            box3 = layout.box()
            box3.label(text='3. 镜头参数（防裁头 / 无损硬切）', icon='CAMERA_DATA')
            for field in ('camera_use_vmd_curve', 'camera_height_scale_mode', 'camera_height_ref'):
                box3.prop(self, field)

    def execute(self, context):
        if self.model.EFF_OT_animation_preview._saved:
            self.report({'ERROR'}, '请先停止正在播放的 EFF 预览')
            return {'CANCELLED'}
        try:
            res = import_vmd_dance(
                context, self.model, self.filepath,
                source_pmx=bpy.path.abspath(self.source_pmx_path) if self.source_pmx_path.strip() else None,
                camera_filepath=bpy.path.abspath(self.camera_vmd_path) if self.camera_vmd_path.strip() else '',
                audio_filepath=bpy.path.abspath(self.audio_path) if self.audio_path.strip() else '',
                avatar_path=bpy.path.abspath(self.avatar_path) if self.avatar_path.strip() else '',
                in_place=self.in_place, bake_ik=self.bake_ik, bake_arm_ik=self.bake_ik,
                preserve_hand_contact=self.preserve_hand_contact,
                close_facing_claps=self.close_facing_claps,
                foot_ground_clamp=self.foot_ground_clamp,
                loop=self.loop, rate=int(self.sample_rate),
                camera_height_ref=self.camera_height_ref,
                camera_height_scale_mode=self.camera_height_scale_mode,
                camera_use_vmd_curve=self.camera_use_vmd_curve)
        except (OSError, ValueError, KeyError, TypeError, OverflowError, RuntimeError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        lead = res['results'][0]
        parts = [f"{len(res['results'])} 套骨架", f"{lead['bones']} 根骨骼", f"{lead['face_morphs']} 条表情"]
        if res['camera']:
            parts.append(f"无损镜头({res['camera']['cuts']} 处硬切, height_ref={res['camera']['height_ref']:.4f}m)"
                         if res['camera']['use_vmd_curve'] else f"镜头({res['camera']['cuts']} 处硬切)")
        if res['audio']:
            parts.append('已绑音频主时钟')
        self.report({'INFO'}, '一键舞蹈导入完成：' + ' · '.join(parts))
        if res['warnings']:
            self.report({'WARNING'}, '体检提示：' + '；'.join(res['warnings']))
        return {'FINISHED'}


class EFF_OT_import_vmd(ImportHelper, bpy.types.Operator):
    bl_idname = 'eiem.import_vmd'
    bl_label = '导入 VMD 到游戏骨架'
    bl_options = {'UNDO', 'INTERNAL'}
    filename_ext = '.vmd'
    filter_glob: StringProperty(default='*.vmd', options={'HIDDEN'})
    switch_group: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    source_pmx_path: StringProperty(name='源模型 PMX', subtype='FILE_PATH',
                                    description='使用动作原始模型的骨长、层级与 IK 定义')
    avatar_path: StringProperty(name='表情预览 Avatar JSON', subtype='FILE_PATH',
                                description='可选。用于 Blender 预览与按目标角色 Avatar 择优匹配表情控制器')
    face_map_path: StringProperty(name='自定义表情映射表 JSON', subtype='FILE_PATH',
                                  description='可选。覆盖或扩展内置 VMD 表情查表（EFF_VMD_FACE_MAP/1）')
    distance_scale: bpy.props.FloatProperty(name='VMD 位移比例', default=0, min=0, soft_max=1,
                                            description='0 按目标腿长自动换算，正值手动指定单位比例')
    in_place: BoolProperty(name='原地播放', default=True,
                           description='移除全亲和中心的水平移动（舞台走位/多人舞蹈请关闭或改用「一键导入 VMD 舞蹈」）')
    bake_ik: BoolProperty(name='转换 VMD 脚部 IK', default=True,
                          description='将启用的 VMD 脚部目标转换为可编辑腿骨曲线，游戏 IK 仍正常求解')
    preserve_hand_contact: BoolProperty(name='手部地标与合掌防穿模', default=True,
                                        description='按终末地掌厚与臂长比例保持合掌与触身手位，不畸变手指')
    close_facing_claps: BoolProperty(name='自动闭合拍手缝隙', default=True)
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
        for field in ('source_pmx_path', 'avatar_path', 'face_map_path', 'use_shape_keys', 'distance_scale',
                      'in_place', 'bake_ik', 'preserve_hand_contact', 'close_facing_claps',
                      'start_frame', 'end_frame', 'sample_rate'):
            layout.prop(self, field)

    def execute(self, context):
        if self.model.EFF_OT_animation_preview._saved:
            self.report({'ERROR'}, '请先停止正在播放的 EFF 预览')
            return {'CANCELLED'}
        try:
            switch_ui = self.model._addon.shortcut_ui
            group = switch_ui.require_group(context.scene, self.switch_group) if self.switch_group else None
            comp = eiem_vmd_retarget.RetargetCompensation(
                preserve_hand_contact=self.preserve_hand_contact,
                landmark_arm_ik=self.preserve_hand_contact,
                landmark_weight=1.0 if self.preserve_hand_contact else 0.0,
                close_facing_claps=self.close_facing_claps)
            result = import_motion(
                context, self.model, self.filepath,
                avatar_path=bpy.path.abspath(self.avatar_path) if self.avatar_path else '',
                face_map_path=bpy.path.abspath(self.face_map_path) if self.face_map_path else '',
                factor=self.distance_scale, in_place=self.in_place, bake_ik=self.bake_ik,
                use_shape_keys=self.use_shape_keys, start=self.start_frame, end=self.end_frame,
                rate=int(self.sample_rate), compensation=comp,
                source_pmx=bpy.path.abspath(self.source_pmx_path) if self.source_pmx_path else None)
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
