"""Selection and sampling for an additive Format 3 animation Mod."""

from dataclasses import dataclass
import math
from types import SimpleNamespace

import bpy
from mathutils import Matrix, Quaternion, Vector

if __package__:
    from . import eiem_face_rig, eiem_vmd_face, eiem_vmd_retarget
else:
    import eiem_face_rig
    import eiem_vmd_face
    import eiem_vmd_retarget


def selection(context, addon, *, selected=None, active=None, companions=None):
    """Select an animation Mod from armatures and optional effect roots."""
    if selected is None:
        selected = context.selected_objects
        active = context.view_layer.objects.active
    selected = [obj for obj in selected if not obj.get(eiem_face_rig.PROP_PICKER_TAG)]
    rigs = {obj for obj in selected if obj.type == 'ARMATURE'}
    if not rigs or any(obj.type != 'CAMERA' and not addon.effect_editor.export_roots([obj])
                       for obj in selected if obj not in rigs):
        return None
    native = {rig for rig in rigs if rig.get('eiem_author_package')
              and any(addon.is_source_bone(bone) for bone in rig.data.bones)}
    game_rig = next(iter(native)) if len(native) == 1 else active
    if game_rig not in native:
        raise ValueError('请最后选中 EFF 导入的目标游戏骨架，使它成为活动对象')
    source_package = game_rig['eiem_author_package']
    candidates = []
    meshes = [] if companions is None else list(companions)
    if any(obj.find_armature() not in rigs for obj in meshes):
        raise ValueError('列表中的追加网格必须绑定骨架')
    if any(obj.find_armature() == game_rig for obj in meshes):
        raise ValueError('动画目标的游戏网格无需加到清单；列表内网格必须绑定追加骨架')
    for obj in context.scene.objects:
        if obj.type != 'MESH' or addon.effect_editor.root_of(obj):
            continue
        rig = obj.find_armature()
        if rig == game_rig:
            if (obj.get('eiem_author_package') == source_package and obj.get('eiem_render_section')
                    and obj.data.get('eiem_section')):
                candidates.append(obj)
        elif companions is None and rig in rigs and not obj.hide_render:
            meshes.append(obj)
    if not candidates:
        raise ValueError(game_rig.name + ' 缺少同一 EFF 来源的游戏网格')
    # Prefer an actual LOD0 renderer with a broad native palette. Use source
    # identity to break ties, then prefer the imported object over derived copies.
    target = min(candidates, key=lambda obj: (
        addon.lod.mesh_export_target(obj)[2],
        -len(addon.parse_json_property(obj, 'eiem_bone_paths_json', [])),
        addon.lod.mesh_export_target(obj)[:2], bool(obj.get('eiem_part_section')), obj.name_full))
    missing = rigs - {game_rig} - {obj.find_armature() for obj in meshes}
    if missing:
        raise ValueError('所选骨架没有可导出的蒙皮网格：' + ', '.join(sorted(r.name for r in missing)))
    source_meshes = {target.data: target}
    for obj in context.scene.objects:
        if (obj.type == 'MESH' and obj.find_armature() == game_rig
                and obj.data.shape_keys and not addon.effect_editor.root_of(obj)
                and all(addon.lod.mesh_export_target(obj)[:2])):
            source_meshes.setdefault(obj.data, obj)
    return target, sorted(meshes, key=lambda obj: obj.name_full), tuple(source_meshes.values())


def _local_trs(matrix, label):
    position, rotation, scale = matrix.decompose()
    rebuilt = Matrix.LocRotScale(position, rotation, scale)
    if (not all(math.isfinite(v) for row in matrix for v in row)
            or min(scale) <= 0 or max(abs(v) for row in matrix-rebuilt for v in row) > 1e-4):
        raise ValueError('动画骨骼含无法导出的缩放或剪切：' + label)
    rotation.normalize()
    return tuple(position), (rotation.x, rotation.y, rotation.z, rotation.w), tuple(scale)


def _motion_basis(rig, game_rig, basis):
    return basis.inverted() @ game_rig.matrix_world.inverted() @ rig.matrix_world @ basis


@dataclass(frozen=True)
class Export:
    target: object
    visibility_key: str
    additive: bool
    source_meshes: tuple = ()

    def independent_rest(self, rig, game_rig, records, addon):
        placement = _motion_basis(rig, game_rig, addon.unity_transform_matrix_to_blender_basis())
        _, root, _ = records[0]
        empty_root = not root[0]
        if empty_root:
            _, _, p, q, s = root
            placement = placement @ Matrix.LocRotScale(Vector(p), Quaternion((q[3], *q[:3])), Vector(s))
        result = []
        for bone, record, _ in records:
            path, parent, p, q, s = record
            if parent == (0 if empty_root else -1):
                local = Matrix.LocRotScale(Vector(p), Quaternion((q[3], *q[:3])), Vector(s))
                record = (path, parent, *_local_trs(placement @ local, bone.name))
            result.append(record)
        return result

    def compile(self, addon, meshes, game_rig, records_by_rig, skeleton_ids, include_hotkeys,
                source_meshes=(), animation_ids=None):
        model = addon.shape_animation
        meshes = sorted([*meshes, *source_meshes], key=lambda obj: obj.name_full)
        groups = {}
        controls = {obj.as_pointer(): {row['shape']: row for row in
                    addon.native_export.shape_controls(addon, obj, include_hotkeys)} for obj in meshes}
        for rig in records_by_rig:
            for clip in rig.eiem_bone_animations:
                if clip.identity:
                    groups.setdefault(clip.identity, ({}, {}))[0][rig] = clip
        for obj in meshes:
            for clip in obj.data.eiem_shape_animations:
                if clip.identity:
                    groups.setdefault(clip.identity, ({}, {}))[1][obj.data] = clip
        bone_tracks = []
        shape_tracks = {obj.as_pointer(): [] for obj in meshes}
        for identity, (bones, shapes) in sorted(groups.items()):
            members = [*bones.values(), *shapes.values()]
            clip = members[0]
            if not clip.enabled or (animation_ids is not None and identity not in animation_ids):
                continue
            settings = model.group_settings(clip)
            if any(model.group_settings(member) != settings for member in members):
                raise ValueError('动作组成员的播放设置不一致：' + clip.label)
            scope = SimpleNamespace(identity=identity, **settings)
            duration = (scope.end-scope.start)/(bpy.context.scene.render.fps/bpy.context.scene.render.fps_base)
            if duration <= 0:
                raise ValueError(clip.label + ' 的结束帧必须大于起始帧')
            count = max(2, math.ceil(duration*scope.sample_rate)+1)
            bone_tracks.extend(_bone_samples(addon, game_rig, records_by_rig, bones, scope,
                                             skeleton_ids, duration, count, include_hotkeys))
            for obj in meshes:
                member = shapes.get(obj.data)
                if member:
                    pointer = obj.as_pointer()
                    tracks = model.export_clips(obj, addon, include_hotkeys, clips=[member],
                                               control_records=controls[pointer])
                    for track in tracks:
                        track['clock'] = 'clip'
                    shape_tracks[pointer].extend(tracks)
        if not bone_tracks and not any(shape_tracks.values()):
            raise ValueError('请在「动画」中加入并启用属于所选骨架或网格的骨骼、表情或形态键动画')
        return bone_tracks, shape_tracks, {key: list(rows.values()) for key, rows in controls.items()}


def _bone_samples(addon, game_rig, records_by_rig, clips, scope, skeleton_ids,
                  duration, count, include_hotkeys):
    model = addon.shape_animation
    scene = bpy.context.scene
    basis = addon.unity_transform_matrix_to_blender_basis()
    inverse = basis.inverted()
    frames = [scope.start+(scope.end-scope.start)*i/(count-1) for i in range(count)]
    plans, saved = [], []
    original_frame = scene.frame_current, scene.frame_subframe
    sample_width = 0
    for rig, clip in clips.items():
        if not clip.action:
            raise ValueError(rig.name + ' 缺少骨骼 Action')
        animation = rig.animation_data
        if animation and (animation.drivers or any(not track.mute for track in animation.nla_tracks)):
            raise ValueError(rig.name + ' 含驱动器或 NLA，请先将骨骼动画烘焙为 Action')
        records = records_by_rig[rig]
        selected = set(model.bone_curves(rig, clip))
        faces = model.face_curves(rig, clip)
        if rig == game_rig and selected - {bone.name for bone, _, _ in records}:
            raise ValueError(rig.name + ' 的动作包含新增骨骼，请将该骨骼绑定到独立的追加模型')
        face_plan = None
        if rig != game_rig and faces:
            avatar = getattr(clip, 'face_avatar_path', '') or next(
                (member.face_avatar_path for member in rig.eiem_bone_animations
                 if member.action == clip.action and member.face_avatar_path), '')
            if avatar:
                face_plan = eiem_vmd_face.face_plan(bpy.path.abspath(avatar), faces,
                    eiem_vmd_retarget.source_bones(rig), basis, require_matching_rest=False)
                selected.update(face_plan[0])
            elif eiem_face_rig.has_avatar(rig):
                face_plan = eiem_face_rig.build_legacy_face_plan(rig, faces, basis)
                if face_plan is not None:
                    selected.update(face_plan[0])
            else:
                print('[EFF] ' + rig.name + ' 的独立骨架无表情 Avatar，游戏表情未导出')
        if rig != game_rig:
            # Constraints and object placement may move unkeyed bones on an
            # isolated rig. Capture the evaluated result for the whole rig.
            selected.update(bone.name for bone, _, _ in records)
        transforms = {}
        for bone, (path, _parent, p, q, s), _ in records:
            if bone.name not in selected:
                continue
            display = bone.parent.matrix_local.inverted() @ bone.matrix_local if bone.parent else bone.matrix_local
            rest = Matrix.LocRotScale(Vector(p), Quaternion((q[3], *q[:3])), Vector(s))
            transforms[bone.name] = (path, rest @ (inverse @ display @ basis).inverted(), [])
        sample_width += 10*len(transforms) + (len(faces) if rig == game_rig else 0)
        plans.append((rig, clip, transforms, faces, face_plan))
    if count*sample_width > 32*1024*1024:
        raise ValueError('动画采样点超出编码预算，请降低采样率或缩短帧范围')

    result = []
    suspended = []
    with eiem_face_rig.suspend_live_solver():
        try:
            samples = []
            for rig, clip, transforms, faces, face_plan in plans:
                facial = (eiem_vmd_face.sample_face(faces, face_plan, frames)
                          if face_plan else {})
                if transforms:
                    had_animation = rig.animation_data is not None
                    animation = rig.animation_data_create()
                    saved.append((rig, animation.action, animation.action_slot, had_animation))
                    animation.action = clip.action
                    animation.action_slot = next(slot for slot in clip.action.slots if slot.handle == clip.slot_handle)
                samples.append((rig, transforms, facial))
            if any(transforms for _, transforms, _ in samples):
                suspended = model.suspend_unrelated_meshes(scene, [game_rig, *(rig for rig, _, _ in samples)])
                depsgraph = bpy.context.evaluated_depsgraph_get()
                depsgraph.update()
                for index, frame in enumerate(frames):
                    whole = math.floor(frame)
                    scene.frame_set(whole, subframe=frame-whole)
                    game_world = game_rig.evaluated_get(depsgraph).matrix_world.inverted()
                    for rig, transforms, facial in samples:
                        if not transforms:
                            continue
                        evaluated = rig.evaluated_get(depsgraph)
                        placement = inverse @ game_world @ evaluated.matrix_world @ basis
                        for name, (path, conversion, values) in transforms.items():
                            pose = evaluated.pose.bones[name]
                            local = pose.parent.matrix.inverted() @ pose.matrix if pose.parent else pose.matrix
                            local = conversion @ inverse @ local @ basis
                            if rig != game_rig:
                                if not path:
                                    # Runtime supplies the mount for an empty path.
                                    placement = placement @ local
                                    continue
                                if not pose.parent or (pose.parent.name in transforms and
                                                       not transforms[pose.parent.name][0]):
                                    local = placement @ local
                            if name in facial:
                                local = local @ inverse @ Matrix.LocRotScale(*facial[name][index]) @ basis
                            p, q, s = _local_trs(local, name)
                            values.append((*p, *q, *s))
            for rig, _, transforms, faces, _ in plans:
                face_tracks = ({name: [min(1., max(0., float(curve.evaluate(f)))) for f in frames]
                                for name, curve in faces.items()} if rig == game_rig else {})
                if not transforms and not face_tracks:
                    continue
                identity = model.runtime_identity(scope)
                skeleton = skeleton_ids[rig]
                tracks = [dict(path=path, samples=values)
                          for path, _, values in transforms.values() if path]
                data = addon.bone_animation.encode_animation(dict(
                    id=identity, skeleton=skeleton, duration=duration, sample_rate=scope.sample_rate,
                    loop=scope.loop, tracks=tracks)) if tracks else None
                result.append(dict(id=identity, _groupIdentity=scope.identity, skeleton=skeleton, data=data,
                    label=scope.label, key=scope.hotkey if include_hotkeys else '', duration=duration,
                    speed=scope.speed, speedVariable=scope.speed_variable or None, loop=scope.loop,
                    autoplay=scope.autoplay, sample_rate=scope.sample_rate, clock='clip', face_tracks=face_tracks))
        finally:
            model.restore_suspended_meshes(suspended)
            for rig, action, slot, had_animation in reversed(saved):
                if not had_animation:
                    rig.animation_data_clear()
                else:
                    rig.animation_data.action = action
                    if action and slot:
                        rig.animation_data.action_slot = slot
            if saved:
                scene.frame_set(original_frame[0], subframe=original_frame[1])
    return result
