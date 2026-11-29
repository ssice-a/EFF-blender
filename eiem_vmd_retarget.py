"""Bake VMD body and foot controllers into the target armature's pose space."""
from functools import lru_cache
import math
from typing import NamedTuple
from mathutils import Matrix, Quaternion, Vector


ROOT_TRACKS = ('全ての親', 'センター', 'グルーブ')
SOURCE_LEG_LENGTH = 10.62420198
SOURCE_HIPS_FROM_CENTER = (0, 4.74919, -0.51217)
SOURCE_GROOVE_FROM_CENTER = (0, 0.2, 0)
SOURCE_FOOT_FROM_IK_PARENT = (0, 0.79506, 0)
BODY_TRACKS = {
    '下半身': 'Bip001_Pelvis', '上半身': 'Bip001_Spine',
    '上半身2': 'Bip001_Spine2',
    '首': 'Bip001_Neck', '頭': 'Bip001_Head',
}
SIDE_TRACKS = {
    '肩': 'Clavicle', '腕': 'UpperArm', 'ひじ': 'Forearm', '手首': 'Hand',
    '足': 'Thigh', 'ひざ': 'Calf', '足首': 'Foot', 'つま先': 'Toe0',
}
BODY_PARENTS = {
    'Bip001_Pelvis': None, 'Bip001_Spine': None,
    'Bip001_Spine2': 'Bip001_Spine', 'Bip001_Neck': 'Bip001_Spine2', 'Bip001_Head': 'Bip001_Neck',
}
# Tda reference directions from Sasye/EIEM DirectVmdGetCanonicalSourceChildDirection.
STANCE = {
    'Bip001_Spine': ('Bip001_Spine2', (0, .9990, .0440)),
    'Bip001_Spine2': ('Bip001_Neck', (0, .9990, .0440)),
    'Bip001_Neck': ('Bip001_Head', (0, 1, -.0099)),
}
for side, tag in (('左', 'L'), ('右', 'R')):
    prefix = f'Bip001_{tag}_'
    for name, target in SIDE_TRACKS.items():
        BODY_TRACKS[side + name] = prefix + target
    for chain in (('Clavicle', 'UpperArm', 'Forearm', 'Hand'), ('Thigh', 'Calf', 'Foot', 'Toe0')):
        parent = 'Bip001_Spine2' if chain[0] == 'Clavicle' else 'Bip001_Pelvis'
        for joint in chain:
            BODY_PARENTS[prefix + joint] = parent
            parent = prefix + joint
    sign = 1 if tag == 'L' else -1
    for limb, child, direction in (
        ('Clavicle', 'UpperArm', (.9687, -.2480, .0138)),
        ('UpperArm', 'Forearm', (.7941, -.6076, .0120)),
        ('Forearm', 'Hand', (.7962, -.6047, -.0182)),
    ):
        STANCE[prefix + limb] = (prefix + child, (sign * direction[0], *direction[1:]))
    for finger, name in enumerate(('親指', '人指', '中指', '薬指', '小指')):
        for joint, suffix in enumerate(('', '1', '2')):
            BODY_TRACKS[side + name + str(joint + (finger != 0))] = f'Bip001_{tag}_Finger{finger}{suffix}'


def source_bones(rig):
    """Resolve canonical names from imported paths, including renamed Blender bones."""
    names = {}
    for bone in rig.data.bones:
        if path := bone.get('eiem_path'):
            names.setdefault(str(path).rsplit('/', 1)[-1], []).append(bone)
    return {name: bones[0] for name, bones in names.items() if len(bones) == 1}


def _position(values):
    x, y, z = values
    # Upstream MMD->Unity Y rotation, then EFF Unity->Blender basis.
    return Vector((x, z, y))


def _transform(track, frame, bezier, translate):
    first, second, phase = track.interval(frame)
    a, qa, _ = first
    b, qb, interpolation = second
    position = None
    if translate:
        offsets = [x + (y - x) * bezier(interpolation, axis, phase)
                   if x != y else x for axis, (x, y) in enumerate(zip(a, b))] if phase else a
        position = _position(offsets)

    def rotation(values):
        x, y, z, w = values
        return Quaternion((w, -x, -z, -y)).normalized() if any(values) else Quaternion()

    result = rotation(qa)
    if qa != qb and phase:
        result = result.slerp(rotation(qb), bezier(interpolation, 3, phase))
    return position, result


def _knee_normal(thigh, calf, foot):
    upper = (calf.head_local - thigh.head_local).normalized()
    lower = (foot.head_local - calf.head_local).normalized()
    forward = Vector((0, -1, 0)).cross(upper)
    normal = upper.cross(lower)
    if normal.length_squared < .035 ** 2:
        normal = forward if forward.length_squared > 1e-8 else upper.orthogonal()
    elif normal.dot(forward) < 0:
        normal.negate()
    return thigh.matrix_local.to_quaternion().inverted() @ normal.normalized()


def _solve_leg(hip, ankle, thigh_length, calf_length, target, knee_normal, fallback):
    toward = target - hip
    if toward.length < 1e-6:
        toward = ankle - hip
    direction = toward.normalized()
    distance = max(abs(thigh_length - calf_length) + 1e-6,
                   min(toward.length, thigh_length + calf_length - 1e-6))
    # Project the oriented hinge onto the solve plane. Projecting the FK knee
    # position instead can reverse the bend when the goal crosses the thigh.
    bend = direction.cross(knee_normal)
    if bend.length_squared < 1e-8:
        bend = fallback - direction * fallback.dot(direction)
    if bend.length_squared < 1e-8:
        bend = direction.orthogonal()
    along = (distance ** 2 + thigh_length ** 2 - calf_length ** 2) / (2 * distance)
    height = math.sqrt(max(0, thigh_length ** 2 - along ** 2))
    return hip + direction * along + bend.normalized() * height, hip + direction * distance


class BodyPlan(NamedTuple):
    mapping: dict
    root: object
    root_channels: tuple
    legs: list
    twists: list
    used: set


def body_plan(motion, bones, bake_ik):
    mapping = {}
    used = set()
    for source, target in BODY_TRACKS.items():
        if target not in bones:
            continue
        before, after = [], [source + '+']
        if source in ('下半身', '上半身'):
            before = ['腰', '+' + source]
        elif source == '上半身2':
            before, after = ['上半身1', '上半身1.5', '+上半身1.5', '+上半身2'], ['上半身3']
        elif source[1:] in ('足', 'ひざ', '足首'):
            before = [source + 'D']
            if source[1:] == '足':
                before.insert(0, '-腰')
        elif source[1:] == '肩':
            before = [source + 'P', source + 'P+']
        elif source[1:] == '腕':
            before = ['-' + source[0] + '肩P+', '-' + source[0] + '肩P', source + '+']
            after = []
        names = tuple(key for key in (*before, source, *after) if key.lstrip('-') in motion.bones)
        if names:
            mapping[target] = names
            used.update(key.lstrip('-') for key in names)
    root = bones.get('Bip001')
    root_channels = tuple(name for name in (*ROOT_TRACKS, 'グルーブ+') if name in motion.bones and root)
    used.update(root_channels)
    legs = []
    if bake_ik and root:
        for side, tag in (('左', 'L'), ('右', 'R')):
            ik = side + '足IK'
            chain = tuple(bones.get(f'Bip001_{tag}_{joint}') for joint in ('Thigh', 'Calf', 'Foot', 'Toe0'))
            if ik not in motion.bones or not all(chain[:3]):
                continue
            if ik in motion.ik and not any(motion.ik[ik].values):
                continue
            if chain[1].parent != chain[0] or chain[2].parent != chain[1]:
                continue
            parent = side + '足IK親'
            toe = side + 'つま先IK'
            legs.append((ik, parent, toe, chain))
            used.update(motion.bones.keys() & {ik, parent, toe})

    twists = []
    for side, tag in (('左', 'L'), ('右', 'R')):
        prefix = f'Bip001_{tag}_'
        for source, limb, child in (('腕', 'UpperArm', 'Forearm'), ('手', 'Forearm', 'Hand')):
            track = next((name for name in (side + source + '捩', side + source + '捩れ')
                          if name in motion.bones), None)
            if track is None or prefix + limb not in bones or prefix + child not in bones:
                continue
            start, end = bones[prefix + limb], bones[prefix + child]
            axis = end.head_local - start.head_local
            if axis.length_squared < 1e-10:
                continue
            targets = [(index * .5, bone) for index in (1, 2)
                       if (bone := bones.get(f'{prefix}{limb}_SP_twist_{index}')) and bone.parent == start]
            source_axis = _position(STANCE[prefix + limb][1]).normalized()
            twists.append((track, prefix + child, source_axis, axis.normalized(), targets))
            used.add(track)
    return BodyPlan(mapping, root, root_channels, legs, twists, used)


def distance_scale(bones):
    lengths = []
    for tag in ('L', 'R'):
        thigh, calf, foot = (bones.get(f'Bip001_{tag}_{joint}') for joint in ('Thigh', 'Calf', 'Foot'))
        if thigh and calf and foot:
            lengths.append((calf.head_local - thigh.head_local).length +
                           (foot.head_local - calf.head_local).length)
    return sum(lengths) / len(lengths) / SOURCE_LEG_LENGTH if lengths and min(lengths) > 1e-5 else .08


def _frame(forward, lateral):
    forward = forward.normalized()
    normal = forward.cross(lateral).normalized()
    return Matrix((forward, normal.cross(forward), normal)).transposed().to_quaternion()


def _stance_alignments(bones):
    result = {}
    for name, (child, source) in STANCE.items():
        if name in bones and child in bones:
            target = bones[child].head_local - bones[name].head_local
            if target.length_squared > 1e-10:
                result[name] = _position(source).rotation_difference(target)
    for tag, sign in (('L', 1), ('R', -1)):
        prefix = f'Bip001_{tag}_'
        hand, index, middle, little = (bones.get(prefix + name) for name in ('Hand', 'Finger1', 'Finger2', 'Finger4'))
        if all((hand, index, middle, little)):
            forward = middle.head_local - hand.head_local
            lateral = index.head_local - little.head_local
            if forward.cross(lateral).length_squared > 1e-12:
                source_frame = _frame(_position((sign * .7215610, -.5386600, -.0537414)),
                                      _position((sign * .1079320, -.0332500, -.5565567)))
                result[prefix + 'Hand'] = _frame(forward, lateral) @ source_frame.inverted()
    return result


def _root_pose(transforms, origin, center_bind, groove_offset, factor, in_place):
    identity, zero = Quaternion(), Vector((0, 0, 0))
    empty = (zero, identity)
    base_p, base_q = transforms.get('全ての親', empty)
    center_p, center_q = transforms.get('センター', empty)
    groove_p, groove_q = transforms.get('グルーブ', empty)
    extra_p, extra_q = transforms.get('グルーブ+', empty)
    travel = (base_p + base_q @ center_p) * factor
    removed = Vector((travel.x, travel.y, 0)) if in_place else zero
    through_center = base_q @ center_q
    through_groove = through_center @ groove_q
    root_rotation = through_groove @ extra_q
    groove_position = (travel + base_q @ center_bind +
                       through_center @ (groove_offset + groove_p * factor) +
                       through_groove @ (extra_p * factor))
    root_offset = groove_position - root_rotation @ (center_bind + groove_offset) - removed
    return root_offset, root_rotation, origin + base_p * factor - removed, base_q


def sample_body(motion, plan, bones, frames, factor, in_place, bezier):
    mapping, root, root_channels, legs, twists, used = plan
    pelvis = bones.get('Bip001_Pelvis')
    spine = bones.get('Bip001_Spine')
    driven = set(mapping)
    if 'Bip001_Pelvis' in driven and spine:
        driven.add('Bip001_Spine')  # MMD's torso and hips are siblings.
    driven.update(child for _, child, _, _, _ in twists)
    affected = {bones[name] for name in driven}
    affected.update(b for _, _, _, chain in legs for b in chain[:3])
    affected.update(b for _, _, _, _, targets in twists for _, b in targets)
    if root_channels:
        affected.add(root)
    tracks = {bone.name: [] for bone in sorted(affected, key=lambda item: item.name)}
    if not tracks:
        return tracks
    needed = set(affected)
    for bone in affected:
        needed.update(bone.parent_recursive)
    ordered = sorted(needed, key=lambda bone: len(bone.parent_recursive))
    parents = {bone: bone.parent for bone in ordered}
    rests = {bone: bone.matrix_local.to_quaternion() for bone in ordered}
    inverse_rests = {bone: rest.inverted() for bone, rest in rests.items()}
    local_rest = {bone: inverse_rests[parent] @ rests[bone] if parent else rests[bone]
                  for bone, parent in parents.items()}
    offset = {bone: inverse_rests[parent] @ (bone.head_local - parent.head_local)
              if parent else bone.head_local for bone, parent in parents.items()}
    origin = root.parent.head_local if root and root.parent else Vector((0, 0, 0))
    bind_factor = distance_scale(bones)
    hips = pelvis.head_local - origin if pelvis else Vector((0, 0, 0))
    center_bind = hips - _position(SOURCE_HIPS_FROM_CENTER) * bind_factor
    groove_offset = _position(SOURCE_GROOVE_FROM_CENTER) * bind_factor
    ik_parent_offset = _position(SOURCE_FOOT_FROM_IK_PARENT) * bind_factor
    inverse_alignments = {name: correction.inverted() for name, correction in _stance_alignments(bones).items()}
    knee_normals = {thigh: _knee_normal(thigh, calf, foot) for _, _, _, (thigh, calf, foot, _) in legs}
    identity = Quaternion()
    zero = Vector((0, 0, 0))
    empty = (zero, identity)
    body_names = {bones[name]: name for name in driven}
    root_head = root.head_local - origin if root else zero
    translated = set(root_channels)
    for name, parent, toe, _ in legs:
        translated.update((name, parent, toe))
    input_tracks = [(name, motion.bones[name], name in translated) for name in used]
    bezier = lru_cache(maxsize=4096)(bezier)
    output_bones = [(bone, tracks[bone.name]) for bone in affected]
    unit_scale = Vector((1, 1, 1))

    for frame in frames:
        transforms = {name: _transform(track, frame, bezier, translate)
                      for name, track, translate in input_tracks}
        rotations = {}
        for name, sources in mapping.items():
            q = Quaternion()
            for source in sources:
                sample = transforms[source.lstrip('-')][1]
                q = q @ (sample.inverted() if source.startswith('-') else sample)
            rotations[name] = q
        twist_poses = {}
        for source, child, source_axis, axis, targets in twists:
            sample = transforms[source][1]
            angle = 2 * math.atan2(Vector((sample.x, sample.y, sample.z)).dot(source_axis), sample.w)
            angle = (angle + math.pi) % (2 * math.pi) - math.pi
            rotations[child] = Quaternion(source_axis, angle) @ rotations.get(child, identity)
            for fraction, bone in targets:
                twist_poses[bone] = Quaternion(inverse_rests[bone] @ axis, angle * fraction)

        root_offset, root_rotation, foot_origin, base_q = _root_pose(
            transforms, origin, center_bind, groove_offset, factor, in_place)

        # Upstream evaluates the MMD hierarchy first, then aligns each world
        # rotation using the reference stance and converts to target locals.
        source_world = {}
        for name, parent in BODY_PARENTS.items():
            source_world[name] = source_world.get(parent, root_rotation) @ rotations.get(name, identity)
        pose, world_rotations = {}, {}
        for bone in ordered:
            parent_rotation = world_rotations.get(parents[bone], identity)
            rest = parent_rotation @ local_rest[bone]
            loc, delta = zero, twist_poses.get(bone, identity)
            if bone == root and root_channels:
                loc = inverse_rests[bone] @ (root_offset + root_rotation @ root_head - root_head)
                delta = rest.inverted() @ root_rotation @ rests[bone]
            elif name := body_names.get(bone):
                if name in source_world:
                    desired = source_world[name] @ inverse_alignments.get(name, identity) @ rests[bone]
                    delta = rest.inverted() @ desired
                else:
                    # Finger controls are local deltas in the upstream rig.
                    delta = inverse_rests[bone] @ rotations[name] @ rests[bone]
            pose[bone] = (loc, delta)
            world_rotations[bone] = rest @ delta

        def world(bone):
            loc, q = pose[bone]
            p = offset[bone] + local_rest[bone] @ loc
            rot = local_rest[bone] @ q
            parent = parents[bone]
            if parent:
                parent_p, parent_q = world(parent)
                return parent_p + parent_q @ p, parent_q @ rot
            return p, rot

        def aim(bone, orientation):
            parent = parents[bone]
            parent_rotation = world(parent)[1] if parent else identity
            rest = parent_rotation @ local_rest[bone]
            pose[bone] = (pose[bone][0], rest.inverted() @ orientation)

        for name, parent, toe_name, (thigh, calf, foot, toe) in legs:
            toggle = motion.ik.get(name)
            if toggle and not toggle.enabled(frame):
                continue
            p, q = transforms[name]
            parent_p, parent_q = transforms.get(parent, empty)
            foot_offset = foot.head_local - origin
            target = foot_origin + base_q @ (foot_offset - ik_parent_offset + parent_p * factor +
                                             parent_q @ (ik_parent_offset + p * factor))
            hip, thigh_q = world(thigh)
            knee, calf_q = world(calf)
            ankle, _ = world(foot)
            solved_knee, solved_ankle = _solve_leg(hip, ankle, offset[calf].length,
                                                   offset[foot].length, target,
                                                   thigh_q @ knee_normals[thigh],
                                                   base_q @ Vector((0, -1, 0)))
            aim(thigh, (knee - hip).rotation_difference(solved_knee - hip) @ thigh_q)
            _, moved_calf_q = world(calf)
            foreleg = moved_calf_q @ offset[foot]
            aim(calf, foreleg.rotation_difference(solved_ankle - solved_knee) @ moved_calf_q)
            foot_target_q = base_q @ parent_q @ q
            toe_toggle = motion.ik.get(toe_name)
            if toe and toe_name in used and (not toe_toggle or toe_toggle.enabled(frame)):
                toe_p, _ = transforms[toe_name]
                foot_to_toe = toe.head_local - foot.head_local
                toe_target = target + foot_target_q @ (foot_to_toe + toe_p * factor)
                foot_dir = foot_target_q @ foot_to_toe
                desired_dir = toe_target - solved_ankle
                if foot_dir.length_squared > 1e-10 and desired_dir.length_squared > 1e-10:
                    foot_target_q = foot_dir.rotation_difference(desired_dir) @ foot_target_q
            aim(foot, foot_target_q @ rests[foot])
        for bone, output in output_bones:
            loc, q = pose[bone]
            output.append((loc, q.normalized(), unit_scale))
    return tracks
