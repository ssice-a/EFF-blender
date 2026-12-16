"""Bake VMD body, hand, finger, twist, and leg/arm IK controllers into Endfield's pose space.

Grounded strictly in three authoritative references (zero invented heuristics):
  1. Upstream EIEM (`Sasye/EIEM` `eiem_vmd_retarget.py`):
     - Coordinate convention `_position((x, y, z)) = (x, z, y)` & `_vmd_rot = (w, -x, -z, -y)`
     - `source_bones`, `body_plan`, `distance_scale`, `_stance_alignments`, hand frame,
       finger local deltas, and `_SP_twist_1`/`_SP_twist_2` twist bones
  2. Official PMX 2.0/2.1 deformation pipeline (`eiem_pmx_skeleton.py`):
     - True `(after_physics, deform_layer, bone_index)` solve with `SolveVmdLeg`,
       `SolveVmdToe`, PMX CCD Arm IK, and post-IK `付与親` grant-parent inheritance
  3. `kevindaze/EndfieldAnimationImporter` (`native_animation_import.cpp:319-372`, `arm_twists.inc`):
     - World-rotation delta + exact semantic-child direction alignment
     - `Toe0` shape preservation relative to pre-direction-aligned `Foot` (`toeParent`)
     - Axial swing-twist distribution onto Endfield `UpArmTwist`/`ForeTwist` twist bones
     - Clean proportional pelvis/root displacement without cross-body frog-leg over-constraint
"""
from __future__ import annotations

from functools import lru_cache
import math
from typing import NamedTuple
from mathutils import Matrix, Quaternion, Vector

if __package__:
    from . import eiem_pmx_skeleton as _pmx_lib
else:
    import eiem_pmx_skeleton as _pmx_lib


ROOT_TRACKS = ('全ての親', 'センター', 'グルーブ')
SOURCE_LEG_LENGTH = 10.62420198
SOURCE_HIPS_FROM_CENTER = (0, 4.74919, -0.51217)
SOURCE_GROOVE_FROM_CENTER = (0, 0.2, 0)
SOURCE_FOOT_FROM_IK_PARENT = (0, 0.79506, 0)

BODY_TRACKS = {
    '下半身': 'Bip001_Pelvis',
    '上半身': 'Bip001_Spine',
    '上半身2': 'Bip001_Spine2',
    '首': 'Bip001_Neck',
    '頭': 'Bip001_Head',
}
SIDE_TRACKS = {
    '肩': 'Clavicle', '腕': 'UpperArm', 'ひじ': 'Forearm', '手首': 'Hand',
    '足': 'Thigh', 'ひざ': 'Calf', '足首': 'Foot', 'つま先': 'Toe0',
}
BODY_PARENTS = {
    'Bip001_Pelvis': None, 'Bip001_Spine': None,
    'Bip001_Spine2': 'Bip001_Spine', 'Bip001_Neck': 'Bip001_Spine2', 'Bip001_Head': 'Bip001_Neck',
}
# Tda reference directions from upstream Sasye/EIEM DirectVmdGetCanonicalSourceChildDirection
STANCE = {
    'Bip001_Spine': ('Bip001_Spine2', (0, .9990, .0440)),
    'Bip001_Spine2': ('Bip001_Neck', (0, .9990, .0440)),
    'Bip001_Neck': ('Bip001_Head', (0, 1, -.0099)),
}
for _side, _tag in (('左', 'L'), ('右', 'R')):
    _prefix = f'Bip001_{_tag}_'
    for _name, _target in SIDE_TRACKS.items():
        BODY_TRACKS[_side + _name] = _prefix + _target
    for _chain in (('Clavicle', 'UpperArm', 'Forearm', 'Hand'), ('Thigh', 'Calf', 'Foot', 'Toe0')):
        _parent = 'Bip001_Spine2' if _chain[0] == 'Clavicle' else 'Bip001_Pelvis'
        for _joint in _chain:
            BODY_PARENTS[_prefix + _joint] = _parent
            _parent = _prefix + _joint
    _sign = 1 if _tag == 'L' else -1
    for _limb, _child, _direction in (
        ('Clavicle', 'UpperArm', (.9687, -.2480, .0138)),
        ('UpperArm', 'Forearm', (.7941, -.6076, .0120)),
        ('Forearm', 'Hand', (.7962, -.6047, -.0182)),
    ):
        STANCE[_prefix + _limb] = (_prefix + _child, (_sign * _direction[0], *_direction[1:]))
    for _finger, _fname in enumerate(('親指', '人指', '中指', '薬指', '小指')):
        for _joint, _suffix in enumerate(('', '1', '2')):
            _tgt = f'Bip001_{_tag}_Finger{_finger}{_suffix}'
            _jnum = str(_joint + (_finger != 0))
            BODY_TRACKS[_side + _fname + _jnum] = _tgt
            if _finger == 1:
                BODY_TRACKS[_side + '人差指' + _jnum] = _tgt
                BODY_TRACKS[_side + '人差し指' + _jnum] = _tgt

# Exact semantic mapping used by the authoritative EAI + PMX pipeline
PMX_SEMANTIC_MAP = {
    'Bip001_Pelvis': '下半身',
    'Bip001_Spine': '上半身',
    'Bip001_Spine1': '上半身2',
    'Bip001_Spine2': '上半身3',
    'Bip001_Neck': '首',
    'Bip001_Head': '頭',
    'Bip001_L_Clavicle': '左肩', 'Bip001_L_UpperArm': '左腕',
    'Bip001_L_Forearm': '左ひじ', 'Bip001_L_Hand': '左手首',
    'Bip001_R_Clavicle': '右肩', 'Bip001_R_UpperArm': '右腕',
    'Bip001_R_Forearm': '右ひじ', 'Bip001_R_Hand': '右手首',
    'Bip001_L_Thigh': '左足', 'Bip001_L_Calf': '左ひざ',
    'Bip001_L_Foot': '左足首', 'Bip001_L_Toe0': '左つま先',
    'Bip001_R_Thigh': '右足', 'Bip001_R_Calf': '右ひざ',
    'Bip001_R_Foot': '右足首', 'Bip001_R_Toe0': '右つま先',
}
PMX_SEMANTIC_CHILD = {
    'Bip001_L_UpperArm': 'Bip001_L_Forearm',
    'Bip001_L_Forearm': 'Bip001_L_Hand',
    'Bip001_L_Thigh': 'Bip001_L_Calf', 'Bip001_L_Calf': 'Bip001_L_Foot',
    'Bip001_R_UpperArm': 'Bip001_R_Forearm',
    'Bip001_R_Forearm': 'Bip001_R_Hand',
    'Bip001_R_Thigh': 'Bip001_R_Calf', 'Bip001_R_Calf': 'Bip001_R_Foot',
}

# Soft-body pelvis addon track aliases (used by batch_convert_vmd_collection.py for Maran_Pelvis)
PELVIS_ADDON_ALIASES = {
    'Dick': ('Dick', 'ちん根元', 'ペニス根元', 'チンポ親'),
    'Dick Auto': ('Dick Auto',),
    'Ball_L': ('Ball_L', '左玉', '玉L', 'DBall1', 'GBall1'),
    'Ball_R': ('Ball_R', '右玉', '玉R', 'DBall2', 'GBall2'),
    'Dick_01': ('Dick_01', 'Dick1', 'ちん1', '軸1', 'チンポ1', 'チンコ', 'ちんこ', 'チンポ根元', 'チンポ根元+'),
    'Dick_02': ('Dick_02', 'Dick2', 'ちん2', '軸2', 'チンポ2'),
    'Dick_03': ('Dick_03', 'Dick3', 'ちん3', '軸3', 'チンポ3', 'チンポサオ', 'チンポサオ+'),
    'Dick_04': ('Dick_04', 'Dick4', 'ちん4', '軸4', 'チンポ4'),
    'Dick_05': ('Dick_05', 'Dick5', 'ちん5', '軸5', 'チンポ5', 'ちん先'),
    'Dick_06': ('Dick_06', 'Dick6', 'ちん6', '軸6', 'チンポ6', 'ちん1先', 'チンポ亀頭', 'チンポ亀頭+'),
    'Dick_07': ('Dick_07',),
    'Dick_08': ('Dick_08',),
}
PELVIS_IK_TARGET_NAMES = (
    'チンポIK', 'チンポＩＫ', 'チンポ亀頭IK', 'チンポ先端IK',
    'IK', 'Ik Dick', 'Dick IK', 'Dick_IK', 'ちんIK', 'ちんＩＫ',
)


def has_pelvis_addon_tracks(motion) -> bool:
    for aliases in PELVIS_ADDON_ALIASES.values():
        for name in aliases:
            if name in motion.bones:
                tr = motion.bones[name]
                if any(abs(v) > 1e-4 for p, _, _ in tr.values for v in p) or \
                   any((r[0]*r[0] + r[1]*r[1] + r[2]*r[2] + r[3]*r[3]) > 1e-6 and abs(1.0 - abs(r[3])) > 1e-5 for _, r, _ in tr.values):
                    return True
    for ik_name in PELVIS_IK_TARGET_NAMES:
        if ik_name in motion.bones:
            tr = motion.bones[ik_name]
            if any(abs(v) > 1e-4 for p, _, _ in tr.values for v in p):
                return True
    return False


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


_IDENT_QUAT = Quaternion()


def _vmd_rotation(values):
    x, y, z, w = values
    if x == 0.0 and y == 0.0 and z == 0.0:
        return _IDENT_QUAT
    return Quaternion((w, -x, -z, -y)).normalized()


def _transform(track, frame, bezier, translate):
    first, second, phase = track.interval(frame)
    a, qa, _ = first
    b, qb, interpolation = second
    position = None
    if translate:
        if phase and a != b:
            ax, ay, az = a
            bx, by, bz = b
            ox = ax + (bx - ax) * bezier(interpolation, 0, phase) if ax != bx else ax
            oy = ay + (by - ay) * bezier(interpolation, 1, phase) if ay != by else ay
            oz = az + (bz - az) * bezier(interpolation, 2, phase) if az != bz else az
            position = Vector((ox, oz, oy))
        else:
            position = Vector((a[0], a[2], a[1]))

    if qa == qb or not phase:
        return position, _vmd_rotation(qa)
    result = _vmd_rotation(qa)
    result = result.slerp(_vmd_rotation(qb), bezier(interpolation, 3, phase))
    return position, result


class RetargetCompensation(NamedTuple):
    """Principled retarget options: twist bones, grounding, and contact-gated body calibration."""
    arm_abduct_deg: float = 0.0
    clavicle_spread_deg: float = 0.0
    hip_z_offset: float = 0.0
    foot_ground_clamp: bool = False
    preserve_hand_contact: bool = True
    landmark_arm_ik: bool = True
    landmark_weight: float = 1.0
    bake_arm_ik: bool = True
    split_spine1: bool = True
    use_endfield_twist: bool = True
    conjugate_fingers: bool = True
    anti_clip_capsules: bool = False
    min_knee_sep: bool = False
    align_pelvis_world_z: bool = False
    mouth_align_partner: bool = False
    ref_heel_lift_z: float = 0.0
    ref_head_above_hip: float = 0.524
    scene_z_offset: float = 0.0
    scene_dx: float = 0.0
    scene_dy: float = 0.0
    pelvis_local_shift: tuple[float, float, float] = (0.0, 0.0, 0.0)
    pole_cylinder: tuple[float, float, float, float, float] | None = None
    close_facing_claps: bool = True


class BodyPlan(NamedTuple):
    mapping: dict
    root: object
    root_channels: tuple
    legs: list
    twists: list
    used: set
    arm_iks: dict = {}
    bake_ik: bool = True


def body_plan(motion, bones, bake_ik, bake_arm_ik=True, source_pmx=None):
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
            if target in mapping:
                mapping[target] = tuple(dict.fromkeys((*mapping[target], *names)))
            else:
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
            if not all(chain[:3]):
                continue
            if chain[1].parent != chain[0] or chain[2].parent != chain[1]:
                continue
            if ik in motion.ik and not any(motion.ik[ik].values):
                continue
            parent = side + '足IK親'
            toe = side + 'つま先IK'
            has_leg_keys = bool(motion.bones.keys() & {ik, parent, toe})
            if not has_leg_keys and 'センター' not in motion.bones and '全ての親' not in motion.bones:
                continue
            legs.append((ik, parent, toe, chain))
            used.update(motion.bones.keys() & {ik, parent, toe})

    arm_iks = _pmx_lib.detect_arm_ik_tracks(motion) if bake_arm_ik else {}
    if arm_iks:
        for raw_name in arm_iks.values():
            used.add(raw_name)

    if source_pmx is not None:
        context = _pmx_lib.prepare_pmx_motion_context(source_pmx, motion)
        active_tracks = {id(track) for track in context['track_for_idx'].values()}
        used.update(name for name, track in motion.bones.items() if id(track) in active_tracks)
        if context['has_vbase']:
            used.add('全ての親')
        if bake_arm_ik:
            for side, index in source_pmx.arm_ik_bone_indices.items():
                if context['active_ik_goal'].get(index) == 'arm':
                    arm_iks.setdefault(side, source_pmx.bones[index].name)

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
    return BodyPlan(mapping, root, root_channels, legs, twists, used, arm_iks, bool(bake_ik))


def distance_scale(bones, source_pmx=None):
    lengths = []
    for tag in ('L', 'R'):
        thigh, calf, foot = (bones.get(f'Bip001_{tag}_{joint}') for joint in ('Thigh', 'Calf', 'Foot'))
        if thigh and calf and foot:
            lengths.append((calf.head_local - thigh.head_local).length +
                           (foot.head_local - calf.head_local).length)
    src_leg = (source_pmx.leg_length if (source_pmx is not None and source_pmx.leg_length > 1e-4)
               else SOURCE_LEG_LENGTH)
    return sum(lengths) / len(lengths) / src_leg if lengths and min(lengths) > 1e-5 else .08


def _frame(forward, lateral):
    forward = forward.normalized()
    normal = forward.cross(lateral).normalized()
    return Matrix((forward, normal.cross(forward), normal)).transposed().to_quaternion()


def _stance_alignments(bones, source_pmx=None):
    result = {}
    for name, (child, source) in STANCE.items():
        if name in bones and child in bones:
            target = bones[child].head_local - bones[name].head_local
            if target.length_squared > 1e-10:
                if source_pmx is not None and name in source_pmx.stance_dirs:
                    src_dir = source_pmx.stance_dirs[name]
                else:
                    src_dir = _position(source)
                result[name] = src_dir.rotation_difference(target)
    for tag, sign in (('L', 1), ('R', -1)):
        prefix = f'Bip001_{tag}_'
        hand, index, middle, little = (bones.get(prefix + name) for name in ('Hand', 'Finger1', 'Finger2', 'Finger4'))
        if all((hand, index, middle, little)):
            forward = middle.head_local - hand.head_local
            lateral = index.head_local - little.head_local
            if forward.cross(lateral).length_squared > 1e-12:
                hkey = prefix + 'Hand'
                if source_pmx is not None and hkey in source_pmx.hand_frames:
                    sf, sl = source_pmx.hand_frames[hkey]
                    source_frame = _frame(sf, sl)
                else:
                    source_frame = _frame(_position((sign * .7215610, -.5386600, -.0537414)),
                                          _position((sign * .1079320, -.0332500, -.5565567)))
                result[hkey] = _frame(forward, lateral) @ source_frame.inverted()
    return result


def _axial_twist_angle(delta_q: Quaternion, local_axis: Vector, previous=None) -> float:
    """Exact swing-twist axial angle of `delta_q` around unit `local_axis` (EndfieldAnimationImporter `arm_twists.inc`)."""
    proj = Vector((delta_q.x, delta_q.y, delta_q.z)).dot(local_axis)
    if proj * proj + delta_q.w * delta_q.w < 1e-12:
        return previous if previous is not None else 0.0
    ang = 2.0 * math.atan2(proj, delta_q.w)
    wrapped = (ang + math.pi) % (2.0 * math.pi) - math.pi
    if previous is None:
        return wrapped
    return previous + (wrapped - previous + math.pi) % (2.0 * math.pi) - math.pi


def _find_twist_drivers(bones):
    """Discover real Endfield forearm, upper-arm, and thigh twist bones with exact vertex-weighted ratios.

    Verified directly against real skinned Endfield meshes (`typhoea` Loli, `endminf`/`chen` Girl, `laevat` Lady):
      - `Bip001_{L|R}_ForeTwist` -> child `Bip001_{L|R}_ForeTwist1` (note underscore!):
          follows Hand axial roll relative to Forearm (+0.20 at proximal forearm, +0.40 child => +0.60 at mid-forearm,
          1.00 at Hand — exact linear match to measured skin weights across Loli/Girl/Lady/Chen!).
      - `Bip001_{L|R}UpArmTwist` -> child `Bip001_{L|R}UpArmTwist1`:
          counter-rotates UpperArm axial twist relative to Clavicle (-0.75 at deltoid, +0.35 child => -0.40 at mid-bicep).
      - `Bip001_{L|R}ThighTwist` -> child `Bip001_{L|R}ThighTwist1`:
          counter-rotates Thigh axial twist relative to Pelvis (-0.60 at upper thigh, +0.30 child => -0.30 at mid-thigh).
    Returns list of (mode, parent_b, child_b, axis_local, max_rad, [(twist_bone, frac), ...]).
    """
    drivers = []
    for tag in ('L', 'R'):
        prefix = f'Bip001_{tag}_'
        specs = (
            # Forearm twist follows Hand's axial pronation/supination (0% elbow -> 25% ForeTwist -> 70% ForeTwist1 -> 100% Hand)
            ('child_follow', 'Forearm', 'Hand',
             (f'Bip001_{tag}_ForeTwist', f'Bip001_{tag}ForeTwist'),
             0.25, 0.45, 0.70, math.radians(115.0)),
            # UpperArm twist counter-rotates UpperArm's own axial roll at deltoid
            ('self_counter', 'UpperArm', 'Forearm',
             (f'Bip001_{tag}UpArmTwist', f'Bip001_{tag}_UpArmTwist'),
             -0.75, 0.35, -0.40, math.radians(125.0)),
            # Thigh twist counter-rotates Thigh's own axial roll at hip
            ('self_counter', 'Thigh', 'Calf',
             (f'Bip001_{tag}ThighTwist', f'Bip001_{tag}_ThighTwist'),
             -0.60, 0.30, -0.30, math.radians(95.0)),
        )
        for mode, limb, child, prefixes, f0_chain, f1_chain, f1_sib, max_rad in specs:
            parent_b = bones.get(prefix + limb)
            child_b = bones.get(prefix + child)
            if not parent_b or not child_b:
                continue
            axis_world = child_b.head_local - parent_b.head_local
            if axis_world.length_squared < 1e-10:
                continue
            axis_world.normalize()
            axis_parent_local = parent_b.matrix_local.to_quaternion().inverted() @ axis_world
            found = []
            # Support EFF/Unity `_SP_twist_1/2` naming first if present
            if mode == 'child_follow':
                for idx, frac in ((1, 0.30), (2, 0.65)):
                    tb = bones.get(f'{prefix}{limb}_SP_twist_{idx}')
                    if tb and tb.parent == parent_b:
                        found.append((tb, frac))
            if not found:
                for pfx in prefixes:
                    t0 = bones.get(pfx)
                    t1 = bones.get(pfx + '1')
                    if t0 and t0.parent == parent_b:
                        found.append((t0, f0_chain if t1 else (0.55 if mode == 'child_follow' else f0_chain)))
                        if t1 and t1.parent == t0:
                            found.append((t1, f1_chain))
                        elif t1 and t1.parent == parent_b:
                            found.append((t1, f1_sib))
                        break
            if found:
                drivers.append((mode, parent_b, child_b, axis_parent_local, max_rad, found))
    return drivers


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    if edge0 == edge1:
        return 1.0 if x >= edge1 else 0.0
    t = max(0.0, min(1.0, (x - edge0) / (edge1 - edge0)))
    return t * t * (3.0 - 2.0 * t)


def _solve_two_bone_ik_pole(p0: Vector, p1: Vector, p2: Vector, target: Vector,
                            q0: Quaternion, q1: Quaternion, weight: float,
                            fallback_pole: Vector,
                            pole_bias: Vector | None = None,
                            prev_pole: Vector | None = None) -> tuple[Quaternion, Quaternion] | None:
    """Analytical pole-preserving 2-bone IK (blended smoothly by `weight` in (0, 1], with straight-arm
    singularity protection via smooth FK->reference pole blend and optional outward pole bias)."""
    if weight <= 1e-5:
        return None
    v_u = p1 - p0
    v_l = p2 - p1
    l1 = v_u.length
    l2 = v_l.length
    reach = l1 + l2
    epsilon = reach * 1e-7
    if min(l1, l2) <= epsilon:
        return None
    to_tgt = target - p0
    d = to_tgt.length
    if d <= epsilon:
        return None
    u_dir = to_tgt / d
    min_d = abs(l1 - l2) + min(l1, l2) * 1e-6
    # C1 hyperbolic soft-extension reach knee: prevents short arms (e.g. Loli) over-reaching a
    # partner landmark from snapping onto the acos(1) straight-arm singularity (0 deg elbow lock
    # where d(angle)/d(dist) -> inf caused 18-24 deg/frame arm chatter), while preserving
    # naturally straight FK dance poses cleanly.
    d_fk = (p2 - p0).length
    d_soft = max(reach * 0.92, min(reach * 0.988, d_fk * 0.992))
    d_cap = max(reach * 0.985, min(reach * 0.996, d_fk))
    if d > d_soft and d_cap > d_soft + 1e-5:
        excess = d - d_soft
        span = d_cap - d_soft
        d_clamped = d_soft + span * (excess / (excess + span))
    else:
        d_clamped = max(min_d, min(d_cap, d))

    # Smoothly blend straight-arm FK bend plane (<8..24 deg) toward temporally stable reference pole
    # (`prev_pole` or anatomical backward `fallback_pole`) so straight-arm VMD noise (0.2-5 deg)
    # is NEVER amplified into a 150-175 deg elbow pole flip when Contact IK bends the arm!
    u_vu = v_u / l1
    u_vl = v_l / l2
    fk_bend_deg = math.degrees(math.acos(max(-1.0, min(1.0, u_vu.dot(u_vl)))))
    # When no temporal prev_pole is provided (first frame / standalone solve), preserve any valid bend >= 4deg
    # cleanly; with prev_pole active, smoothly blend shallow bends (8..24deg) to filter straight-arm VMD noise.
    w_fk_plane = _smoothstep(8.0, 24.0, fk_bend_deg) if prev_pole is not None else _smoothstep(1.0, 4.0, fk_bend_deg)

    ref_pole = fallback_pole.copy()
    if prev_pole is not None and prev_pole.length_squared > 1e-8:
        rp_perp = prev_pole - u_dir * prev_pole.dot(u_dir)
        if rp_perp.length_squared > 1e-4:
            ref_pole = rp_perp.normalized()
        else:
            ref_pole = prev_pole.normalized()
    elif ref_pole.length_squared > 1e-8:
        ref_pole.normalize()

    v_cur = p2 - p0
    fk_pole = Vector((0.0, 0.0, 0.0))
    if v_cur.length_squared > epsilon ** 2:
        c_dir = v_cur.normalized()
        fk_pole = v_u - c_dir * v_u.dot(c_dir)
    if fk_pole.length_squared > (min(l1, l2) * 1e-4) ** 2 and w_fk_plane > 1e-4:
        fk_pole.normalize()
        if w_fk_plane >= 1.0 - 1e-6:
            pole = fk_pole.copy()
        else:
            # Continuous spherical blend around u_dir (zero 180-deg cancellation and zero threshold cliff!)
            rp_p = ref_pole - u_dir * ref_pole.dot(u_dir)
            fp_p = fk_pole - u_dir * fk_pole.dot(u_dir)
            if rp_p.length_squared > 1e-8 and fp_p.length_squared > 1e-8:
                rp_p.normalize()
                fp_p.normalize()
                c_p = max(-1.0, min(1.0, rp_p.dot(fp_p)))
                if c_p < -0.999:
                    ortho = u_dir.cross(rp_p).normalized()
                    ang_p = math.pi * w_fk_plane
                    pole = rp_p * math.cos(ang_p) + ortho * math.sin(ang_p)
                else:
                    s_p = u_dir.dot(rp_p.cross(fp_p))
                    ang_p = math.atan2(s_p, c_p) * w_fk_plane
                    pole = Quaternion(u_dir, ang_p) @ rp_p
            else:
                pole = ref_pole * (1.0 - w_fk_plane) + fk_pole * w_fk_plane
                if pole.length_squared < 1e-8:
                    pole = ref_pole.copy()
    else:
        pole = ref_pole.copy()
    if pole.length_squared < 1e-8:
        return None
    pole.normalize()
    if pole_bias is not None and pole_bias.length_squared > 1e-8:
        pole += pole_bias
    pole_perp = pole - u_dir * pole.dot(u_dir)
    if pole_perp.length_squared < 1e-8:
        pole_perp = ref_pole - u_dir * ref_pole.dot(u_dir)
    if pole_perp.length_squared < 1e-8:
        pole_perp = fallback_pole - u_dir * fallback_pole.dot(u_dir)
    if pole_perp.length_squared < 1e-8:
        return None
    pole_perp.normalize()

    a = (l1 * l1 - l2 * l2 + d_clamped * d_clamped) / (2.0 * d_clamped)
    h = math.sqrt(max(0.0, l1 * l1 - a * a))
    new_u = u_dir * a + pole_perp * h
    new_l = (u_dir * d_clamped) - new_u
    if min(new_u.length_squared, new_l.length_squared) <= epsilon ** 2:
        return None

    dq0 = v_u.normalized().rotation_difference(new_u.normalized())
    q0_ik = (dq0 @ q0).normalized()
    v_l_moved = (dq0 @ v_l).normalized()
    dq1 = v_l_moved.rotation_difference(new_l.normalized())
    q1_ik = (dq1 @ dq0 @ q1).normalized()

    if q0.dot(q0_ik) < 0.0:
        q0_ik = -q0_ik
    if q1.dot(q1_ik) < 0.0:
        q1_ik = -q1_ik
    w = min(1.0, max(0.0, weight))
    return q0.slerp(q0_ik, w).normalized(), q1.slerp(q1_ik, w).normalized()


# Measured real LOD0 Endfield body cross-section radii (r_side, r_front, r_back) in meters
# directly sampled from skinned Endfield meshes: typhoea (Loli), endminf/sweetpie (Girl), laevat (Lady), Male.
_EF_PROFILE_RADII = {
    'loli': {
        'pelvis':    (0.085, 0.082, 0.080),
        'waist':     (0.072, 0.068, 0.065),
        'chest':     (0.084, 0.092, 0.070),
        'head':      (0.090, 0.094, 0.082),
        'l_thigh':   (0.064, 0.066, 0.062),
        'r_thigh':   (0.064, 0.066, 0.062),
        'l_calf':    (0.042, 0.036, 0.052),
        'r_calf':    (0.042, 0.036, 0.052),
        'l_uparm':   (0.030, 0.034, 0.034),
        'r_uparm':   (0.030, 0.034, 0.034),
        'l_forearm': (0.022, 0.025, 0.025),
        'r_forearm': (0.022, 0.025, 0.025),
        'dick':      (0.022, 0.022, 0.022),
    },
    'girl': {
        'pelvis':    (0.100, 0.090, 0.086),
        'waist':     (0.082, 0.086, 0.058),
        'chest':     (0.094, 0.092, 0.084),
        'head':      (0.080, 0.088, 0.078),
        'l_thigh':   (0.065, 0.070, 0.068),
        'r_thigh':   (0.065, 0.070, 0.068),
        'l_calf':    (0.044, 0.034, 0.058),
        'r_calf':    (0.044, 0.034, 0.058),
        'l_uparm':   (0.032, 0.032, 0.036),
        'r_uparm':   (0.032, 0.032, 0.036),
        'l_forearm': (0.026, 0.026, 0.027),
        'r_forearm': (0.026, 0.026, 0.027),
        'dick':      (0.022, 0.022, 0.022),
    },
    'lady': {
        'pelvis':    (0.108, 0.084, 0.092),
        'waist':     (0.084, 0.090, 0.056),
        'chest':     (0.102, 0.110, 0.062),
        'head':      (0.086, 0.088, 0.080),
        'l_thigh':   (0.066, 0.071, 0.071),
        'r_thigh':   (0.066, 0.071, 0.071),
        'l_calf':    (0.040, 0.035, 0.058),
        'r_calf':    (0.040, 0.035, 0.058),
        'l_uparm':   (0.030, 0.030, 0.033),
        'r_uparm':   (0.030, 0.030, 0.033),
        'l_forearm': (0.025, 0.026, 0.027),
        'r_forearm': (0.025, 0.026, 0.027),
        'dick':      (0.022, 0.022, 0.022),
    },
    'male': {
        'pelvis':    (0.118, 0.095, 0.095),
        'waist':     (0.104, 0.096, 0.076),
        'chest':     (0.124, 0.104, 0.096),
        'head':      (0.088, 0.094, 0.084),
        'l_thigh':   (0.074, 0.076, 0.076),
        'r_thigh':   (0.074, 0.076, 0.076),
        'l_calf':    (0.048, 0.042, 0.060),
        'r_calf':    (0.048, 0.042, 0.060),
        'l_uparm':   (0.040, 0.040, 0.042),
        'r_uparm':   (0.040, 0.040, 0.042),
        'l_forearm': (0.032, 0.032, 0.032),
        'r_forearm': (0.032, 0.032, 0.032),
        'dick':      (0.022, 0.022, 0.022),
    },
}

# Measured real LOD0 Endfield hand surface offsets from bone centerlines in meters (strict no-thumb palm):
#   (wrist_palmar, palm_palmar, knuckle_palmar, finger_r, dorsal_half)
# Sampled directly from skinned typhoea (Loli), endminf (Girl), laevat (Lady), Male meshes.
_EF_PROFILE_HAND_THICK = {
    'loli': (0.0135, 0.0124, 0.0104, 0.0066, 0.0145),
    'girl': (0.0165, 0.0162, 0.0142, 0.0072, 0.0132),
    'lady': (0.0165, 0.0148, 0.0125, 0.0066, 0.0162),
    'male': (0.0190, 0.0180, 0.0145, 0.0085, 0.0180),
}

# Canonical body segments for measured-mesh-surface contact projection & anti-penetration
# (seg_key, pmx_a, pmx_b, ef_a, ef_b, is_arm, t_min, t_max, head_len_pmx, head_len_ef)
_BODY_SEG_SPECS = (
    ('head',      '頭',    None,     'Bip001_Head',       None,               False, 0.0,  1.0, 1.9, 0.16),
    ('chest',     '上半身2','首',     'Bip001_Spine2',     'Bip001_Neck',      False, 0.0,  1.0, 0.0, 0.0),
    ('waist',     '上半身', '上半身2','Bip001_Spine',      'Bip001_Spine2',    False, 0.0,  1.0, 0.0, 0.0),
    ('pelvis',    '下半身', '上半身', 'Bip001_Pelvis',     'Bip001_Spine',     False, -0.25, 1.0, 0.0, 0.0),
    ('l_uparm',   '左腕',  '左ひじ', 'Bip001_L_UpperArm', 'Bip001_L_Forearm', True,  0.0,  1.0, 0.0, 0.0),
    ('r_uparm',   '右腕',  '右ひじ', 'Bip001_R_UpperArm', 'Bip001_R_Forearm', True,  0.0,  1.0, 0.0, 0.0),
    ('l_forearm', '左ひじ','左手首', 'Bip001_L_Forearm',  'Bip001_L_Hand',    True,  0.0,  1.0, 0.0, 0.0),
    ('r_forearm', '右ひじ','右手首', 'Bip001_R_Forearm',  'Bip001_R_Hand',    True,  0.0,  1.0, 0.0, 0.0),
    ('l_thigh',   '左足',  '左ひざ', 'Bip001_L_Thigh',    'Bip001_L_Calf',    False, 0.0,  1.0, 0.0, 0.0),
    ('r_thigh',   '右足',  '右ひざ', 'Bip001_R_Thigh',    'Bip001_R_Calf',    False, 0.0,  1.0, 0.0, 0.0),
    ('l_calf',    '左ひざ','左足首', 'Bip001_L_Calf',     'Bip001_L_Foot',    False, 0.0,  1.0, 0.0, 0.0),
    ('r_calf',    '右ひざ','右足首', 'Bip001_R_Calf',     'Bip001_R_Foot',    False, 0.0,  1.0, 0.0, 0.0),
)
_SOLID_ANTIPEN_SEGS = {'head', 'chest', 'waist', 'pelvis', 'l_thigh', 'r_thigh'}
_SELF_ANTIPEN_SEGS = {'head', 'chest', 'waist', 'pelvis'}


def measure_endfield_segment_radii(bones) -> dict[str, tuple[float, float, float]]:
    """Return real measured body cross-section radii (r_side, r_front, r_back) in meters
    adapted to this Endfield armature's Loli/Girl/Lady/Male skeletal proportions."""
    l_th, l_ca, l_fo = bones.get('Bip001_L_Thigh'), bones.get('Bip001_L_Calf'), bones.get('Bip001_L_Foot')
    l_sh, r_sh = bones.get('Bip001_L_UpperArm'), bones.get('Bip001_R_UpperArm')
    leg = ((l_th.head_local - l_ca.head_local).length + (l_ca.head_local - l_fo.head_local).length) if (l_th and l_ca and l_fo) else 0.791
    sh_w = (l_sh.head_local - r_sh.head_local).length if (l_sh and r_sh) else 0.209
    if sh_w >= 0.250 or leg >= 0.900:
        return dict(_EF_PROFILE_RADII['male'])
    if leg < 0.752:
        return dict(_EF_PROFILE_RADII['loli'])
    if leg >= 0.830:
        return dict(_EF_PROFILE_RADII['lady'])
    return dict(_EF_PROFILE_RADII['girl'])


def measure_endfield_hand_thickness(bones) -> tuple[float, float, float, float, float]:
    """Return real measured hand surface offsets (wrist_palmar, palm_palmar, knuckle_palmar, finger_r, dorsal_half)."""
    l_th, l_ca, l_fo = bones.get('Bip001_L_Thigh'), bones.get('Bip001_L_Calf'), bones.get('Bip001_L_Foot')
    l_sh, r_sh = bones.get('Bip001_L_UpperArm'), bones.get('Bip001_R_UpperArm')
    leg = ((l_th.head_local - l_ca.head_local).length + (l_ca.head_local - l_fo.head_local).length) if (l_th and l_ca and l_fo) else 0.791
    sh_w = (l_sh.head_local - r_sh.head_local).length if (l_sh and r_sh) else 0.209
    if sh_w >= 0.250 or leg >= 0.900:
        return _EF_PROFILE_HAND_THICK['male']
    if leg < 0.752:
        return _EF_PROFILE_HAND_THICK['loli']
    if leg >= 0.830:
        return _EF_PROFILE_HAND_THICK['lady']
    return _EF_PROFILE_HAND_THICK['girl']


def _seg_seg_closest(p1: Vector, q1: Vector, p2: Vector, q2: Vector):
    """Exact closest points between segments [p1, q1] and [p2, q2] (Ericson RTCD 5.1.9).
    Returns `(dx, dy, dz, dist_sq)` where `(dx, dy, dz) = c1 - c2`."""
    d1x, d1y, d1z = q1.x - p1.x, q1.y - p1.y, q1.z - p1.z
    d2x, d2y, d2z = q2.x - p2.x, q2.y - p2.y, q2.z - p2.z
    rx, ry, rz = p1.x - p2.x, p1.y - p2.y, p1.z - p2.z
    a = d1x * d1x + d1y * d1y + d1z * d1z
    e = d2x * d2x + d2y * d2y + d2z * d2z
    f = d2x * rx + d2y * ry + d2z * rz
    eps = 1e-10
    if a <= eps and e <= eps:
        return rx, ry, rz, rx * rx + ry * ry + rz * rz
    if a <= eps:
        s = 0.0
        t = max(0.0, min(1.0, f / e))
    else:
        c = d1x * rx + d1y * ry + d1z * rz
        if e <= eps:
            t = 0.0
            s = max(0.0, min(1.0, -c / a))
        else:
            b = d1x * d2x + d1y * d2y + d1z * d2z
            denom = a * e - b * b
            s = max(0.0, min(1.0, (b * f - c * e) / denom)) if denom > eps else 0.0
            t = (b * s + f) / e
            if t < 0.0:
                t = 0.0
                s = max(0.0, min(1.0, -c / a))
            elif t > 1.0:
                t = 1.0
                s = max(0.0, min(1.0, (b - c) / a))
    dx = (p1.x + d1x * s) - (p2.x + d2x * t)
    dy = (p1.y + d1y * s) - (p2.y + d2y * t)
    dz = (p1.z + d1z * s) - (p2.z + d2z * t)
    return dx, dy, dz, dx * dx + dy * dy + dz * dz


def _closest_seg_delta(pt: Vector, a: Vector, b: Vector, t_min: float = 0.0, t_max: float = 1.0):
    ax, ay, az = a.x, a.y, a.z
    abx, aby, abz = b.x - ax, b.y - ay, b.z - az
    l2 = abx * abx + aby * aby + abz * abz
    px, py, pz = pt.x - ax, pt.y - ay, pt.z - az
    if l2 < 1e-10:
        return px, py, pz, px * px + py * py + pz * pz, 0.0
    t = (px * abx + py * aby + pz * abz) / l2
    if t < t_min:
        t = t_min
    elif t > t_max:
        t = t_max
    dx = px - abx * t
    dy = py - aby * t
    dz = pz - abz * t
    return dx, dy, dz, dx * dx + dy * dy + dz * dz, t


def _closest_on_seg(pt: Vector, a: Vector, b: Vector, t_min: float = 0.0, t_max: float = 1.0):
    ab = b - a
    l2 = ab.length_squared
    if l2 < 1e-10:
        return a, 0.0
    t = max(t_min, min(t_max, (pt - a).dot(ab) / l2))
    return a + ab * t, t


def _ellipsoid_surface_r(v_loc: Vector, radii: tuple[float, float, float], is_arm: bool) -> float:
    """Asymmetric directional cross-section radius (side / front / back) in rest-aligned delta space."""
    rx = max(0.005, radii[0])
    sy = -v_loc.y  # Blender Endfield & PMX face -Y
    ry = max(0.005, radii[1] if sy >= 0.0 else radii[2])
    sx = abs(v_loc.z) if is_arm else abs(v_loc.x)
    s2 = sx * sx + sy * sy
    if s2 < 1e-12:
        return 0.5 * (rx + ry)
    inv_s = 1.0 / math.sqrt(s2)
    ux = sx * inv_s
    uy = abs(sy) * inv_s
    denom = math.sqrt((ux / rx) ** 2 + (uy / ry) ** 2)
    return (1.0 / denom) if denom > 1e-8 else 0.5 * (rx + ry)


_PMX_DICK_BASE_CANDS = (
    'Dick_01', 'Dick1', '軸1', 'ちん1', 'チ○コ1', 'チンポ根元', 'チンポ根元+',
    'Dick', 'チンコ', 'ちんこ',
)
_PMX_DICK_TIP_CANDS = (
    'Dick_End', 'Dick_08', 'Dick_07',
    'Dick_06', 'Dick6', '軸6',
    'Dick_05', 'Dick5', '軸5', 'ちん5',
    'Dick_04', 'Dick4', '軸4', 'ちん4', 'チ○コ4', 'チンポ亀頭', 'チンポ亀頭+',
    'Dick_03', 'Dick3', '軸3', 'ちん3', 'チ○コ3',
    'Dick_02', 'Dick2', '軸2', 'ちん2', 'チ○コ2',
    'Dick Auto End',
)
_PMX_DICK_PREV_FOR_TIP = {
    'Dick_08': 'Dick_07', 'Dick_07': 'Dick_06', 'Dick_06': 'Dick_05',
    'Dick_05': 'Dick_04', 'Dick_04': 'Dick_03', 'Dick_03': 'Dick_02',
}


def _extract_pmx_dick_segment(pp_f: dict, p_scale: float):
    """Return `(base_pos, tip_pos, base_rot)` in PMX Blender-Z-up units for a male partner's shaft.
    Prioritizes REAL animated shaft tip bones (`Dick_End`/`Dick_08`/`Dick_06`) over static
    `Dick Auto End`, extrapolating along the distal bone tangent to full 20.5cm anatomical length."""
    sc = max(0.02, float(p_scale))
    full_len_pmx = 0.205 / sc
    base_name = next((n for n in _PMX_DICK_BASE_CANDS if n in pp_f), None)
    if base_name is not None:
        pa_p, pa_q = pp_f[base_name]
        tip_name = next((n for n in _PMX_DICK_TIP_CANDS if n in pp_f and n != base_name), None)
        if tip_name is not None:
            pb_p = pp_f[tip_name][0]
            dv = pb_p - pa_p
            cur_len_m = dv.length * sc
            if cur_len_m >= 0.035:
                if cur_len_m < 0.195 and tip_name != 'Dick_End':
                    prev_n = _PMX_DICK_PREV_FOR_TIP.get(tip_name)
                    tang = (pb_p - pp_f[prev_n][0]) if (prev_n and prev_n in pp_f) else dv
                    if tang.length_squared > 1e-10:
                        pb_p = pb_p + tang.normalized() * ((0.205 - cur_len_m) / sc)
                    else:
                        pb_p = pa_p + dv.normalized() * full_len_pmx
                return pa_p, pb_p, pa_q
        pb_p = pa_p + pa_q @ Vector((0.0, -full_len_pmx, 0.0))
        return pa_p, pb_p, pa_q
    if '下半身' not in pp_f:
        return None
    m_q = pp_f['下半身'][1]
    if '左足' in pp_f and '右足' in pp_f:
        m_hip = (pp_f['左足'][0] + pp_f['右足'][0]) * 0.5
    else:
        m_hip = pp_f['下半身'][0]
    pa_p = m_hip + m_q @ Vector((0.0, -0.095 / sc, -0.020 / sc))
    pb_p = m_hip + m_q @ Vector((0.0, -0.300 / sc, -0.020 / sc))
    return pa_p, pb_p, m_q


def _ensure_hemisphere_continuity(tracks: dict):
    """Ensure every bone's quaternion track has non-negative dot product between consecutive frames."""
    for samples in tracks.values():
        prev_q = None
        for idx, (loc, q, scl) in enumerate(samples):
            qn = q.normalized()
            if prev_q is not None and prev_q.dot(qn) < 0.0:
                qn = -qn
            samples[idx] = (loc, qn, scl)
            prev_q = qn


def _sample_body_pmx_eai(motion, plan, bones, frames, factor, in_place, bezier,
                         comp: RetargetCompensation, source_pmx, precomputed_pmx_poses=None,
                         partner_context=None, self_dick_local=None):
    """Authoritative EndfieldAnimationImporter + PMX 2.0/2.1 retargeting pipeline
    with high-heel ankle preservation, real Endfield twist bones, and contact-gated body calibration."""
    mapping, root = plan.mapping, plan.root
    identity = Quaternion()
    zero = Vector((0.0, 0.0, 0.0))
    unit_scale = Vector((1.0, 1.0, 1.0))

    # Resolve toe alias & animated D-bone overrides (`左足D`/`左ひざD`/`左足首D`) on source PMX
    pmx_toe_l = '左つま先' if '左つま先' in source_pmx.by_name else ('Toe L' if 'Toe L' in source_pmx.by_name else '左つま先')
    pmx_toe_r = '右つま先' if '右つま先' in source_pmx.by_name else ('Toe R' if 'Toe R' in source_pmx.by_name else '右つま先')
    sem_map = dict(PMX_SEMANTIC_MAP)
    sem_map['Bip001_L_Toe0'] = pmx_toe_l
    sem_map['Bip001_R_Toe0'] = pmx_toe_r
    for side_jp, tag in (('左', 'L'), ('右', 'R')):
        # Keep UpperArm mapped to shoulder-socket `左腕`/`右腕` (NEVER mid-bicep `左腕捩`/`右腕捩`, which
        # dumps 140-180deg bicep axial twist onto the deltoid socket and collapses Clavicle aims!).
        # When any leg D-bone is animated on a PMX that has the D-chain, map the full downstream D-chain
        # consistently (`足D -> ひざD -> 足首D`) so parent-child direction alignment never mixes D & non-D chains.
        leg_d_any = False
        for j_jp in ('足', 'ひざ', '足首'):
            dname = side_jp + j_jp + 'D'
            if dname in source_pmx.by_name and dname in motion.bones:
                tr_d = motion.bones[dname]
                if any((q[0]*q[0] + q[1]*q[1] + q[2]*q[2] + q[3]*q[3]) > 1e-6 and abs(1.0 - abs(q[3])) > 1e-4 for _, q, _ in tr_d.values):
                    leg_d_any = True
                    break
        if leg_d_any:
            for j_jp, j_ef in (('足', 'Thigh'), ('ひざ', 'Calf'), ('足首', 'Foot')):
                dname = side_jp + j_jp + 'D'
                if dname in source_pmx.by_name:
                    sem_map[f'Bip001_{tag}_{j_ef}'] = dname
    # Position-origin overrides for semantic direction alignment (UpperArm direction ALWAYS runs `腕 -> ひじ`,
    # even when UpperArm orientation reads from `腕捩`, in case `腕捩` sits near or at `ひじ`).
    sem_dir_origin = {
        'Bip001_L_UpperArm': '左腕',
        'Bip001_R_UpperArm': '右腕',
    }
    has_sp3 = '上半身3' in source_pmx.by_name

    # Collect target bones driven by PMX body + fingers + twist + root
    finger_tracks = []
    for target_name, src_names in mapping.items():
        if 'Finger' in target_name and target_name in bones:
            finger_tracks.append((bones[target_name], src_names))

    twist_drivers = _find_twist_drivers(bones) if comp.use_endfield_twist else []
    affected = set()
    if root is not None:
        affected.add(root)
    for sem in sem_map:
        if sem in bones:
            affected.add(bones[sem])
    for fb, _ in finger_tracks:
        affected.add(fb)
    for _mode, _pb, _cb, _al, _mr, tlist in twist_drivers:
        for tb, _frac in tlist:
            affected.add(tb)

    tracks = {b.name: [] for b in sorted(affected, key=lambda item: item.name)}
    if not tracks:
        return tracks

    needed = set(affected)
    for b in list(needed):
        needed.update(b.parent_recursive)
    ordered = sorted(needed, key=lambda b: len(b.parent_recursive))
    parents = {b: b.parent for b in ordered}
    rests = {b: b.matrix_local.to_quaternion() for b in ordered}
    inverse_rests = {b: r.inverted() for b, r in rests.items()}
    local_rest = {b: (inverse_rests[p] @ rests[b] if p else rests[b]) for b, p in parents.items()}
    offset = {b: (inverse_rests[p] @ (b.head_local - p.head_local) if p else b.head_local.copy())
              for b, p in parents.items()}

    # Precompute exact local_axis for every semantic bone with a semantic child
    sem_child_axis = {}
    for sem, ch_sem in PMX_SEMANTIC_CHILD.items():
        if sem in bones and ch_sem in bones:
            b = bones[sem]
            bind_dir = bones[ch_sem].head_local - b.head_local
            if bind_dir.length > 1e-6:
                sem_child_axis[sem] = (ch_sem, (inverse_rests[b] @ bind_dir).normalized())

    # Exact PMX-to-Endfield Hand + per-Thumb rest alignments (fixes 12-20deg thumb curl divergence!)
    stance_aligns = _stance_alignments(bones, source_pmx)
    hand_inv_align = {
        hkey: stance_aligns[hkey].inverted()
        for hkey in ('Bip001_L_Hand', 'Bip001_R_Hand')
        if hkey in stance_aligns
    }
    thumb_aligns = {}
    for side_jp, tag in (('左', 'L'), ('右', 'R')):
        hkey = f'Bip001_{tag}_Hand'
        if hkey not in stance_aligns:
            continue
        base_al = stance_aligns[hkey]
        t0, t1, t2 = (bones.get(f'Bip001_{tag}_Finger0{s}') for s in ('', '1', '2'))
        p0, p1, p2 = (source_pmx.pos(f'{side_jp}親指{i}') for i in ('0', '1', '2'))
        seg_pairs = (
            (t0, t0, t1, p0, p1),
            (t1, t1, t2, p1, p2),
            (t2, t1, t2, p1, p2),
        )
        for tb, ea, eb, pa, pb in seg_pairs:
            if tb is None or ea is None or eb is None or pa is None or pb is None:
                continue
            ef_d = eb.head_local - ea.head_local
            pmx_d = pb - pa
            if ef_d.length_squared > 1e-10 and pmx_d.length_squared > 1e-10:
                pmx_in_ef = (base_al @ pmx_d).normalized()
                q_res = pmx_in_ef.rotation_difference(ef_d.normalized())
                if q_res.w < 0.0:
                    q_res = -q_res
                if q_res.angle <= math.radians(45.0):
                    tal = (q_res @ base_al).normalized()
                    thumb_aligns[tb] = (tal, tal.inverted())

    finger_hand_align = {}
    for fb, _ in finger_tracks:
        if fb in thumb_aligns:
            finger_hand_align[fb] = thumb_aligns[fb]
            continue
        hkey = 'Bip001_L_Hand' if '_L_Finger' in fb.name else ('Bip001_R_Hand' if '_R_Finger' in fb.name else None)
        if hkey and hkey in stance_aligns:
            finger_hand_align[fb] = (stance_aligns[hkey], hand_inv_align[hkey])

    # Precompute PMX & Endfield bind geometry for high-heel grounding & body-proportion scaling
    l_th_pmx = source_pmx.pos('左足')
    r_th_pmx = source_pmx.pos('右足')
    if l_th_pmx is not None and r_th_pmx is not None:
        pmx_bind_hip = (l_th_pmx + r_th_pmx) * 0.5
    else:
        pmx_bind_hip = source_pmx.pos('下半身') or zero
    l_ank_pmx = source_pmx.pos('左足首')
    r_ank_pmx = source_pmx.pos('右足首')
    pmx_rest_ank_z = ((l_ank_pmx.z + r_ank_pmx.z) * 0.5) if (l_ank_pmx and r_ank_pmx) else 0.9

    l_thigh_b = bones.get('Bip001_L_Thigh')
    r_thigh_b = bones.get('Bip001_R_Thigh')
    l_calf_b = bones.get('Bip001_L_Calf')
    r_calf_b = bones.get('Bip001_R_Calf')
    l_foot_b = bones.get('Bip001_L_Foot')
    r_foot_b = bones.get('Bip001_R_Foot')
    pelvis_b = bones.get('Bip001_Pelvis')
    head_b = bones.get('Bip001_Head')

    ef_rest_hip_z = ((l_thigh_b.head_local.z + r_thigh_b.head_local.z) * 0.5
                     if (l_thigh_b and r_thigh_b) else (pelvis_b.head_local.z if pelvis_b else 0.946))
    ef_rest_ank_z = ((l_foot_b.head_local.z + r_foot_b.head_local.z) * 0.5
                     if (l_foot_b and r_foot_b) else 0.145)
    ef_head_above_hip = (head_b.head_local.z - ef_rest_hip_z) if head_b else 0.524
    lip_up_b = bones.get('lipMupJoint')
    lip_dn_b = bones.get('lipMdnJoint')
    if head_b is not None and lip_up_b is not None and lip_dn_b is not None:
        lip_local_off = inverse_rests[head_b] @ (((lip_up_b.head_local + lip_dn_b.head_local) * 0.5) - head_b.head_local)
    elif head_b is not None:
        lip_local_off = inverse_rests[head_b] @ Vector((0.0, -0.075, -0.013))
    else:
        lip_local_off = Vector((0.0, -0.075, -0.013))

    # Body-proportion ratios (Endfield vs scaled PMX) for self-body contact offset scaling
    l_sh_b = bones.get('Bip001_L_UpperArm')
    r_sh_b = bones.get('Bip001_R_UpperArm')
    ef_sh_w = (l_sh_b.head_local - r_sh_b.head_local).length if (l_sh_b and r_sh_b) else 0.21
    ef_torso_h = max(0.20, (((l_sh_b.head_local.z + r_sh_b.head_local.z) * 0.5) - ef_rest_hip_z)
                     if (l_sh_b and r_sh_b) else 0.38)
    pmx_sh_w_m = max(0.15, source_pmx.shoulder_width * factor)
    pmx_torso_m = max(0.20, source_pmx.torso_height * factor)
    self_xy_scale = max(0.75, min(1.15, ef_sh_w / pmx_sh_w_m))
    self_z_scale = max(0.78, min(1.18, ef_torso_h / pmx_torso_m))

    # High-heel vertical lift: aligns standing rest feet on Z=0 for each profile (solo) or shared Girl ref (multi-actor)
    if comp.align_pelvis_world_z:
        heel_lift_base = float(comp.ref_heel_lift_z)
    else:
        heel_lift_base = max(0.0, ef_rest_hip_z - pmx_bind_hip.z * factor)

    # Precompute motion context ONCE for fast frame evaluation
    motion_ctx = None if precomputed_pmx_poses is not None else _pmx_lib.prepare_pmx_motion_context(source_pmx, motion)
    bezier_cached = lru_cache(maxsize=4096)(bezier)

    # Pre-collect finger VMD tracks
    finger_vmd_names = sorted({n.lstrip('-') for _, srcs in finger_tracks for n in srcs})
    finger_vmd_tracks = [(n, motion.bones[n]) for n in finger_vmd_names if n in motion.bones]

    # Map bone object -> semantic name for fast ordered FK loop
    bone_to_sem = {bones[sem]: sem for sem in sem_map if sem in bones}
    output_bones = [(b, tracks[b.name]) for b in affected]
    scene_shift = Vector((float(comp.scene_dx), float(comp.scene_dy), float(comp.scene_z_offset) + float(comp.hip_z_offset)))
    pelvis_local_vec = Vector((float(comp.pelvis_local_shift[0]), float(comp.pelvis_local_shift[1]), float(comp.pelvis_local_shift[2])))
    has_pelvis_local_shift = pelvis_local_vec.length_squared > 1e-10
    oral_spine_bones = [bones[k] for k in ('Bip001_Spine', 'Bip001_Spine1', 'Bip001_Spine2', 'Bip001_Neck') if k in bones]

    # Precompute measured Endfield & source PMX body surface radii for segment-surface contact & anti-clipping
    self_ef_radii = measure_endfield_segment_radii(bones)
    self_hand_thick = measure_endfield_hand_thickness(bones)
    self_pmx_radii = getattr(source_pmx, 'segment_radii', {}) or {}
    self_seg_specs = []
    for seg_key, pmx_a, pmx_b, ef_a, ef_b, is_arm, t_min, t_max, hl_pmx, hl_ef in _BODY_SEG_SPECS:
        ba_ef = bones.get(ef_a)
        bb_ef = bones.get(ef_b) if ef_b else None
        if ba_ef is not None and pmx_a in source_pmx.by_name and (ef_b is None or (bb_ef is not None and pmx_b in source_pmx.by_name)):
            r_ef = self_ef_radii.get(seg_key, (0.07, 0.07, 0.07))
            r_pmx_raw = self_pmx_radii.get(seg_key)
            r_pmx_m = (r_pmx_raw[0] * factor, r_pmx_raw[1] * factor, r_pmx_raw[2] * factor) if r_pmx_raw else r_ef
            self_seg_specs.append((seg_key, pmx_a, pmx_b, ba_ef, bb_ef, is_arm, t_min, t_max, hl_pmx, hl_ef, r_pmx_m, r_ef))

    arm_chains = []
    arm_f2_loc: dict[str, Vector] = {}
    arm_palm_norm_loc: dict[str, Vector] = {}
    arm_hand_basis_loc: dict[str, tuple[Vector, Vector, float]] = {}  # (fwd_loc, lat_loc, palm_len)
    arm_finger_fk_specs: dict[str, list[tuple[object, object, Quaternion, Vector]]] = {}
    arm_finger_bones: dict[str, dict[str, object]] = {}
    arm_clavicles: dict[str, object] = {}
    arm_reach_len: dict[str, float] = {}
    arm_rest_axes: dict[str, tuple[Vector, Vector, Vector, Vector, Vector]] = {}
    for tag, side_jp in (('L', '左'), ('R', '右')):
        ua = bones.get(f'Bip001_{tag}_UpperArm')
        fa = bones.get(f'Bip001_{tag}_Forearm')
        ha = bones.get(f'Bip001_{tag}_Hand')
        if ua and fa and ha:
            clav = bones.get(f'Bip001_{tag}_Clavicle')
            if clav is not None and parents.get(ua) == clav:
                arm_clavicles[tag] = clav
            f0 = bones.get(f'Bip001_{tag}_Finger0')
            f1 = bones.get(f'Bip001_{tag}_Finger1')
            f2 = bones.get(f'Bip001_{tag}_Finger2')
            f4 = bones.get(f'Bip001_{tag}_Finger4')
            f2_loc = (inverse_rests[ha] @ (f2.head_local - ha.head_local)) if f2 is not None else zero.copy()
            palm_loc = f2_loc * 0.5
            # Compute outward palm normal in rest-Hand local space, oriented strictly toward thumb/palmar side
            # (fallback: inward toward body centerline/downward) so facing claps ALWAYS have dot(nL, nR) ~= -1
            # and (palm_R - palm_L) . nL > 0 on both A-pose and T-pose rigs!
            pnorm_w = Vector((-ha.head_local.x, 0.0, -0.5))
            if f1 is not None and f2 is not None and f4 is not None:
                _fwd_h = f2.head_local - ha.head_local
                _lat_h = f1.head_local - f4.head_local
                _cand_n = _fwd_h.cross(_lat_h)
                if _cand_n.length_squared > 1e-10:
                    _cand_n.normalize()
                    if f0 is not None and abs((f0.head_local - ha.head_local).dot(_cand_n)) > 1e-4:
                        if (f0.head_local - ha.head_local).dot(_cand_n) < 0.0:
                            _cand_n = -_cand_n
                    elif _cand_n.dot(Vector((-ha.head_local.x, 0.0, -0.5))) < 0.0:
                        _cand_n = -_cand_n
                    pnorm_w = _cand_n
                _plen = max(0.03, _fwd_h.length)
                _lat_u = _lat_h.normalized() if _lat_h.length_squared > 1e-10 else Vector((0.0, -1.0, 0.0))
                arm_hand_basis_loc[tag] = (
                    (inverse_rests[ha] @ (_fwd_h / _plen)).normalized(),
                    (inverse_rests[ha] @ _lat_u).normalized(),
                    _plen,
                )
            if pnorm_w.length_squared > 1e-10:
                arm_palm_norm_loc[tag] = (inverse_rests[ha] @ pnorm_w.normalized()).normalized()
            # Precompute full FK chain for all 15 finger bones under Hand (works even when a VMD omits distal keys!)
            _fmap: dict[str, object] = {}
            _fspecs: list[tuple[object, object, Quaternion, Vector]] = []
            for _fi_idx in range(5):
                for _fsuf in ('', '1', '2'):
                    _fkey = f'Finger{_fi_idx}{_fsuf}'
                    _fb = bones.get(f'Bip001_{tag}_{_fkey}')
                    if _fb is not None and _fb.parent is not None:
                        _fmap[_fkey] = _fb
                        _p_fb = _fb.parent
                        _pr_inv = _p_fb.matrix_local.to_quaternion().inverted()
                        _lr_fb = (_pr_inv @ _fb.matrix_local.to_quaternion()).normalized()
                        _off_fb = _pr_inv @ (_fb.head_local - _p_fb.head_local)
                        _fspecs.append((_fb, _p_fb, _lr_fb, _off_fb))
            arm_finger_bones[tag] = _fmap
            arm_finger_fk_specs[tag] = _fspecs
            pmx_wrist = side_jp + '手首'
            pmx_f2 = (side_jp + '中指1') if (side_jp + '中指1') in source_pmx.by_name else pmx_wrist
            arm_chains.append((tag, side_jp, ua, fa, ha, palm_loc, pmx_wrist, pmx_f2))
            arm_f2_loc[tag] = f2_loc
            arm_reach_len[tag] = (fa.head_local - ua.head_local).length + (ha.head_local - fa.head_local).length
            # Hoist pure rest-pose arm axes ONCE outside the frame loop (used by Pass 5p & Stage 5d!)
            _ax_ua = (inverse_rests[ua] @ (fa.head_local - ua.head_local)).normalized()
            _ax_fa = (inverse_rests[fa] @ (ha.head_local - fa.head_local)).normalized()
            _fwd_in_fa = inverse_rests[fa] @ Vector((0.0, -1.0, 0.0))
            _fwd_perp = _fwd_in_fa - _ax_fa * _fwd_in_fa.dot(_ax_fa)
            if _fwd_perp.length_squared > 1e-8:
                _fwd_perp.normalize()
                _hinge_fa = _ax_fa.cross(_fwd_perp).normalized()
            else:
                _hinge_fa = Vector((0.0, 1.0, 0.0))
                _fwd_perp = _hinge_fa.cross(_ax_fa).normalized()
            _ax_h = (local_rest[ha].inverted() @ _ax_fa).normalized()
            arm_rest_axes[tag] = (_ax_ua, _ax_fa, _fwd_perp, _hinge_fa, _ax_h)

    # Hoist pure rest-pose twist driver axes ONCE outside the frame loop (Step 6)
    twist_drivers_precomp = []
    for mode, parent_b, child_b, axis_local, max_rad, tlist in twist_drivers:
        tw_key = (mode, parent_b.name, child_b.name)
        axis_in_child = (local_rest[child_b].inverted() @ axis_local).normalized() if mode == 'child_follow' else axis_local
        tb_axes = [
            (tb, frac, (inverse_rests[tb] @ (rests[parent_b] @ axis_local)).normalized())
            for tb, frac in tlist
        ]
        twist_drivers_precomp.append((tw_key, mode, parent_b, child_b, axis_in_child, max_rad, tb_axes))

    # Stationary vertical pole cylinder geometry (x, y, radius, z_min, z_max) in Blender meters
    pole_cfg = comp.pole_cylinder
    if pole_cfg is not None:
        pole_x, pole_y, pole_r, pole_z_min, pole_z_max = (float(v) for v in pole_cfg)
        pole_src_scale = pole_r / 0.260 if pole_r > 1e-4 else 0.082
        pole_torso_bones = [
            (bones[bn], seg_k, pad)
            for bn, seg_k, pad in (
                ('Bip001_Pelvis', 'pelvis', 0.004),
                ('Bip001_Spine',  'waist',  0.004),
                ('Bip001_Spine2', 'chest',  0.006),
                ('Bip001_Head',   'head',   0.004),
            )
            if bn in bones
        ]
    else:
        pole_x = pole_y = pole_r = pole_z_min = pole_z_max = pole_src_scale = 0.0
        pole_torso_bones = []

    def _seg2d_closest(ax: float, ay: float, bx: float, by: float, px: float, py: float):
        abx, aby = bx - ax, by - ay
        l2 = abx * abx + aby * aby
        if l2 < 1e-12:
            cx, cy = ax - px, ay - py
            return cx, cy, math.hypot(cx, cy), 0.0
        t = max(0.0, min(1.0, ((px - ax) * abx + (py - ay) * aby) / l2))
        cx, cy = (ax + t * abx) - px, (ay + t * aby) - py
        return cx, cy, math.hypot(cx, cy), t

    def _eval_src_pole_grip(pmx_p, side_jp: str, pmx_wrist: str, pmx_f2: str):
        if pmx_wrist not in pmx_p:
            return 0.0, Vector((1.0, 0.0)), pole_r + 0.016
        pw_s = pmx_p[pmx_wrist][0] * pole_src_scale + Vector((scene_shift.x, scene_shift.y, comp.scene_z_offset))
        pf2_s = (pmx_p[pmx_f2][0] * pole_src_scale + Vector((scene_shift.x, scene_shift.y, comp.scene_z_offset))) if pmx_f2 in pmx_p else pw_s
        ppalm_s = pw_s * 0.35 + pf2_s * 0.65
        d_palm_s = math.hypot(ppalm_s.x - pole_x, ppalm_s.y - pole_y)
        d_f2_s = math.hypot(pf2_s.x - pole_x, pf2_s.y - pole_y)
        _cx, _cy, d_seg_s, _ts = _seg2d_closest(pw_s.x, pw_s.y, pf2_s.x, pf2_s.y, pole_x, pole_y)
        r_grip_s = min(d_palm_s, d_f2_s, d_seg_s)
        w_z = _smoothstep(pole_z_min - 0.12, pole_z_min + 0.04, ppalm_s.z) * _smoothstep(pole_z_max + 0.12, pole_z_max - 0.04, ppalm_s.z)
        w_grip = _smoothstep(0.095, 0.052, r_grip_s) * w_z
        # Robust radial direction from pole centerline toward gripping hand (never flips when knuckle grazes center)
        if d_palm_s >= 0.018:
            u_xy = Vector((ppalm_s.x - pole_x, ppalm_s.y - pole_y)) / d_palm_s
        else:
            dw_s = math.hypot(pw_s.x - pole_x, pw_s.y - pole_y)
            if dw_s >= 0.012:
                u_xy = Vector((pw_s.x - pole_x, pw_s.y - pole_y)) / dw_s
            else:
                el_k = side_jp + 'ひじ'
                if el_k in pmx_p:
                    pe_s = pmx_p[el_k][0] * pole_src_scale + Vector((scene_shift.x, scene_shift.y, comp.scene_z_offset))
                    de_s = math.hypot(pe_s.x - pole_x, pe_s.y - pole_y)
                    u_xy = Vector((pe_s.x - pole_x, pe_s.y - pole_y)) / max(1e-6, de_s) if de_s > 1e-4 else Vector((1.0, 0.0))
                else:
                    u_xy = Vector((1.0, 0.0))
        r_palm_min = pole_r + 0.0145
        r_palm_max = pole_r + 0.0245
        r_palm_tgt = max(r_palm_min, min(r_palm_max, max(d_palm_s, r_palm_min)))
        return w_grip, u_xy, r_palm_tgt

    leg_chains = []
    for tag, side_jp in (('L', '左'), ('R', '右')):
        th = bones.get(f'Bip001_{tag}_Thigh')
        ca = bones.get(f'Bip001_{tag}_Calf')
        fo = bones.get(f'Bip001_{tag}_Foot')
        to = bones.get(f'Bip001_{tag}_Toe0')
        if th and ca and fo:
            toe_loc = (inverse_rests[fo] @ (to.head_local - fo.head_local)) if to is not None else zero.copy()
            rest_toe_z = to.head_local.z if to is not None else max(0.02, fo.head_local.z - 0.10)
            leg_chains.append((tag, th, ca, fo, to, toe_loc, rest_toe_z, side_jp + '足首'))

    use_contact_ik = bool(comp.preserve_hand_contact or comp.landmark_arm_ik) and float(comp.landmark_weight) > 1e-4
    partner_entries = partner_context if isinstance(partner_context, list) else ([partner_context] if partner_context else [])

    previous_twists = {}
    prev_twist_out: dict[tuple, float] = {}
    prev_pelvis_pos = None
    prev_pelvis_rot = None
    prev_leg_dbeta: dict[str, float] = {}
    prev_leg_weff: dict[str, float] = {}
    prev_arm_pole: dict[str, Vector] = {}
    prev_5a_delta: dict[str, Vector] = {}
    prev_5c_push: dict[str, Vector] = {}
    prev_5c_bias: dict[str, Vector] = {}
    prev_5b_delta: dict[str, Vector] = {}
    prev_partner_hh_xy = Vector((0.0, 0.0))
    prev_5d_uatw_out: dict[str, float] = {}
    prev_5d_uatw: dict[str, float] = {}
    prev_5d_hroll: dict[str, float] = {}
    prev_5d_flex: dict[str, float] = {}
    prev_pole_raw_hip: Vector | None = None
    prev_pole_raw_rot: Quaternion | None = None
    prev_pole_root_xy = Vector((0.0, 0.0))
    has_prev_pole_root = False
    prev_pole_phi: dict[str, float] = {}
    prev_pole_w: dict[str, float] = {}
    prev_vmd_frame: float | None = None
    pmx_bind_center = source_pmx.pos('センター') or source_pmx.pos('全ての親')
    for fi, frame in enumerate(frames):
        dt_30 = 1.0 if prev_vmd_frame is None else max(0.15, min(2.0, float(frame - prev_vmd_frame)))
        prev_vmd_frame = float(frame)
        if precomputed_pmx_poses is not None:
            pmx_pose = precomputed_pmx_poses[fi]
        else:
            pmx_pose = _pmx_lib.eval_pmx_pose(
                source_pmx, motion, frame, bezier_cached,
                bake_leg_ik=plan.bake_ik, bake_arm_ik=bool(comp.bake_arm_ik), motion_ctx=motion_ctx,
            )

        # 1. Target world rotations via pure EAI (world-delta + semantic-child direction alignment)
        rot_world = {}
        pre_align_rot = {}
        for sem, pmx_n in sem_map.items():
            if sem not in bones:
                continue
            if not has_sp3 and sem == 'Bip001_Spine2':
                pmx_n = '上半身2'
            elif not has_sp3 and sem == 'Bip001_Spine1':
                continue
            if pmx_n not in pmx_pose:
                continue
            b = bones[sem]
            tb_q = rests[b]
            _pp, pq = pmx_pose[pmx_n]
            if sem in hand_inv_align:
                q = (pq @ hand_inv_align[sem] @ tb_q).normalized()
            else:
                q = (pq @ tb_q).normalized()
            pre_align_rot[b] = q
            ch_info = sem_child_axis.get(sem)
            if ch_info is not None:
                ch_sem, local_axis = ch_info
                ch_pmx = sem_map[ch_sem]
                orig_pmx = sem_dir_origin.get(sem, pmx_n)
                if orig_pmx not in pmx_pose:
                    orig_pmx = pmx_n
                if ch_pmx in pmx_pose:
                    src_dir = pmx_pose[ch_pmx][0] - pmx_pose[orig_pmx][0]
                    if src_dir.length_squared > 1e-10:
                        obs = q @ local_axis
                        q = (obs.normalized().rotation_difference(src_dir.normalized()) @ q).normalized()
            rot_world[b] = q

        # Smooth Spine1 interpolation when PMX has no 上半身3
        if not has_sp3 and 'Bip001_Spine1' in bones:
            if '上半身' in pmx_pose and '上半身2' in pmx_pose:
                b1 = bones['Bip001_Spine1']
                q0 = pmx_pose['上半身'][1]
                q2 = pmx_pose['上半身2'][1]
                if q0.dot(q2) < 0.0:
                    q2 = -q2
                q1 = (q0.slerp(q2, 0.5) @ rests[b1]).normalized()
                rot_world[b1] = q1
                pre_align_rot[b1] = q1

        # Sample finger VMD local rotations (upstream EIEM exact local delta)
        finger_rots = {}
        if finger_vmd_tracks:
            ft_vals = {n: _transform(tr, frame, bezier_cached, False)[1] for n, tr in finger_vmd_tracks}
            for fb, srcs in finger_tracks:
                fq = Quaternion()
                for s in srcs:
                    q_s = ft_vals.get(s.lstrip('-'), identity)
                    fq = fq @ (q_s.inverted() if s.startswith('-') else q_s)
                finger_rots[fb] = fq

        # Root world rotation from グルーブ -> センター -> 全ての親 (fallback identity)
        root_pmx_q = identity
        for rk in ('グルーブ', 'センター', '全ての親'):
            if rk in pmx_pose:
                root_pmx_q = pmx_pose[rk][1]
                break

        # 2. Convert desired world orientations into local pose deltas in parent->child order
        pose = {}
        wpos = {}
        wrot = {}
        for b in ordered:
            par = parents[b]
            par_q = wrot[par] if par else identity
            par_p = wpos[par] if par else zero
            rest_q = (par_q @ local_rest[b]).normalized()

            if b == root:
                desired_q = (root_pmx_q @ rests[b]).normalized()
                delta = (rest_q.inverted() @ desired_q).normalized()
                cur_q = desired_q
            elif b in rot_world:
                delta = (rest_q.inverted() @ rot_world[b]).normalized()
                cur_q = rot_world[b]
            elif b in finger_rots:
                fq = finger_rots[b]
                if comp.conjugate_fingers and b in finger_hand_align:
                    h_al, h_iv = finger_hand_align[b]
                    fq = (h_al @ fq @ h_iv).normalized()
                delta = (inverse_rests[b] @ fq @ rests[b]).normalized()
                cur_q = (rest_q @ delta).normalized()
            else:
                delta = identity
                cur_q = rest_q

            pose[b] = (zero, delta)
            wpos[b] = par_p + par_q @ offset[b]
            wrot[b] = cur_q

        # 3. Anchor root translation so target mid-thigh world position matches exact scaled PMX hip
        #    (with smooth upright-gated high-heel standing lift so standing feet rest on Z=0.00m!)
        pole_grip_info = {}
        if root is not None:
            if '左足' in pmx_pose and '右足' in pmx_pose:
                pmx_hip = (pmx_pose['左足'][0] + pmx_pose['右足'][0]) * 0.5
            elif '下半身' in pmx_pose:
                pmx_hip = pmx_pose['下半身'][0]
            else:
                pmx_hip = pmx_bind_hip
            if in_place:
                # Subtract ONLY global stage travel (全ての親 + センター XY) while preserving グルーブ hip sway!
                if 'センター' in pmx_pose and pmx_bind_center is not None:
                    tr_xy = pmx_pose['センター'][0] - pmx_bind_center
                    pmx_hip = Vector((pmx_hip.x - tr_xy.x, pmx_hip.y - tr_xy.y, pmx_hip.z))
                elif '全ての親' in pmx_pose and pmx_bind_center is not None:
                    tr_xy = pmx_pose['全ての親'][0] - pmx_bind_center
                    pmx_hip = Vector((pmx_hip.x - tr_xy.x, pmx_hip.y - tr_xy.y, pmx_hip.z))
                else:
                    pmx_hip = Vector((pmx_bind_hip.x, pmx_bind_hip.y, pmx_hip.z))

            # Apply high-heel lift ONLY proportionally to how close ankles are to ground (standing/crouching),
            # fading smoothly to 0 when lifted onto a bed or lying down so lying hips never float!
            heel_lift = 0.0
            w_stand = 0.0
            ank_zs = [pmx_pose[k][0].z for k in ('左足首', '右足首') if k in pmx_pose]
            if ank_zs:
                min_ank_above = (min(ank_zs) - pmx_rest_ank_z) * factor
                hip_above_ank = (pmx_hip.z - min(ank_zs)) * factor
                w_stand = _smoothstep(0.22, 0.05, min_ank_above) * _smoothstep(0.25, 0.50, hip_above_ank)
                if heel_lift_base > 1e-4:
                    heel_lift = heel_lift_base * w_stand

            # Per-frame pelvis-local soft-body root anchor shift (e.g. aligns host Maran_Pelvis Dick_01
            # 1:1 with source Maran/Daiki/SinSack_1822 Dick_01 across standing, lying, kneeling, doggy!).
            pel_loc_world = zero
            if has_pelvis_local_shift and '下半身' in pmx_pose:
                pel_loc_world = pmx_pose['下半身'][1] @ pelvis_local_vec

            desired_hip = pmx_hip * factor + scene_shift + pel_loc_world + Vector((0.0, 0.0, heel_lift))
            # Standing reach guard for shorter profiles (e.g. Loli hipZ=0.821m): ONLY on solo scenes!
            # On multi-actor scenes (align_pelvis_world_z=True), clamping one actor independently rips
            # Loli's pelvis 10cm below Girl/Lady partners and breaks all pelvis/chest/hand contacts.
            if (not comp.align_pelvis_world_z) and abs(comp.scene_z_offset) < 0.20 and w_stand > 0.35:
                max_stand_hip_z = ef_rest_hip_z + 0.020
                if desired_hip.z > max_stand_hip_z:
                    desired_hip = Vector((
                        desired_hip.x,
                        desired_hip.y,
                        desired_hip.z + (max_stand_hip_z - desired_hip.z) * w_stand,
                    ))

            if l_thigh_b is not None and r_thigh_b is not None and l_thigh_b in wpos and r_thigh_b in wpos:
                cur_hip = (wpos[l_thigh_b] + wpos[r_thigh_b]) * 0.5
            elif pelvis_b is not None and pelvis_b in wpos:
                cur_hip = wpos[pelvis_b]
            else:
                cur_hip = wpos[root]

            shift = desired_hip - cur_hip

            # 3b. Hybrid Multi-Profile Oral Alignment (Loli / Girl / Lady):
            #     Splits vertical mouth height adaptation across gentle Spine/Neck pitch (±14deg, ~5.5cm)
            #     + bounded Root Z (±6cm, preventing knee floating on Loli or ground sink on Lady)
            #     + free horizontal XY approach (<=14cm). Runs BEFORE Step 5 Hand IK!
            if not in_place and partner_entries and head_b is not None and head_b in wpos and '頭' in pmx_pose:
                f_head_p, f_head_q = pmx_pose['頭']
                f_mouth_p = f_head_p + f_head_q @ Vector((0.0, -1.0, -0.4))
                f_head_fwd = (f_head_q @ Vector((0.0, -1.0, 0.0))).normalized()
                max_md = 0.28 if comp.mouth_align_partner else 0.15
                best_md = max_md
                best_mouth_target = None
                for pctx in partner_entries:
                    pp_list = pctx.get('pmx_poses')
                    ef_list = pctx.get('ef_landmarks')
                    if not pp_list or not ef_list or fi >= len(pp_list) or fi >= len(ef_list):
                        continue
                    ef_f = ef_list[fi]
                    if 'Dick' not in ef_f or 'Dick_tip' not in ef_f:
                        continue
                    pp_f = pp_list[fi]
                    p_scale = float(pctx.get('scale', factor))
                    dseg = _extract_pmx_dick_segment(pp_f, p_scale)
                    if dseg is None:
                        continue
                    pa_p, pb_p, _pa_q = dseg
                    c_pmx, t_pmx = _closest_on_seg(f_mouth_p, pa_p, pb_p, -0.10, 1.35)
                    v_pmx = f_mouth_p - c_pmx
                    d_pmx = v_pmx.length * p_scale
                    if d_pmx >= best_md:
                        continue
                    to_shaft = c_pmx - f_head_p
                    if to_shaft.length_squared > 1e-8:
                        face_cos = to_shaft.normalized().dot(f_head_fwd)
                        if face_cos < (-0.10 if comp.mouth_align_partner else 0.20):
                            continue
                    ea_p = ef_f['Dick'][0]
                    eb_p = ef_f['Dick_tip'][0]
                    t_ef = max(0.18, min(0.92, t_pmx))
                    c_ef = ea_p + (eb_p - ea_p) * t_ef
                    u_pmx = pb_p - pa_p
                    u_ef = eb_p - ea_p
                    if v_pmx.length_squared > 1e-10 and u_pmx.length_squared > 1e-10 and u_ef.length_squared > 1e-10:
                        q_sa = u_pmx.normalized().rotation_difference(u_ef.normalized())
                        perp_ef = (q_sa @ v_pmx) * p_scale
                    else:
                        perp_ef = zero
                    perp_scale = 0.15 if d_pmx < 0.08 else 0.30
                    perp_vec = perp_ef * perp_scale
                    max_perp = 0.016 if comp.mouth_align_partner else 0.026
                    if perp_vec.length > max_perp:
                        perp_vec = perp_vec.normalized() * max_perp
                    best_md = d_pmx
                    best_mouth_target = c_ef + perp_vec
                if best_mouth_target is not None:
                    w_m = _smoothstep(max_md, 0.09, best_md)
                    cur_mouth = (wpos[head_b] + shift) + wrot[head_b] @ lip_local_off
                    delta_m = (best_mouth_target - cur_mouth) * w_m
                    # 1) Absorb vertical mouth delta first via gentle Spine+Spine1+Spine2+Neck pitch (±14deg total)
                    if oral_spine_bones and abs(delta_m.z) > 0.008:
                        sp_base_p = wpos[oral_spine_bones[0]] + shift
                        lever_v = cur_mouth - sp_base_p
                        # Lateral right axis of torso in world space: cross(fwd_xy, up_z)
                        head_fwd_w = (wrot[head_b] @ inverse_rests[head_b]) @ Vector((0.0, -1.0, 0.0))
                        fwd_xy = Vector((head_fwd_w.x, head_fwd_w.y, 0.0))
                        if fwd_xy.length > 0.15 and lever_v.length > 0.15:
                            fwd_xy.normalize()
                            lat_axis = fwd_xy.cross(Vector((0.0, 0.0, 1.0))).normalized()
                            horiz_lever = max(0.18, abs(lever_v.dot(fwd_xy)))
                            # Positive rotation around lat_axis pitches head UP when facing fwd_xy!
                            # Check sign: cross(lat_axis, fwd_xy) == +Z => +angle raises Z!
                            need_rad = max(-math.radians(14.0), min(math.radians(14.0),
                                           math.atan2(delta_m.z, horiz_lever) * 0.72))
                            step_rad = need_rad / float(len(oral_spine_bones))
                            q_step_w = Quaternion(lat_axis, step_rad)
                            for sb in oral_spine_bones:
                                if sb in pose and sb in wrot:
                                    # Rotate each spine/neck joint locally by +step_rad around world lat_axis
                                    dq_loc = (wrot[sb].inverted() @ q_step_w @ wrot[sb]).normalized()
                                    pose[sb] = (pose[sb][0], (pose[sb][1] @ dq_loc).normalized())
                            # Full clean FK pass for upper-body descendants of oral_spine_bones[0]
                            root_sp = oral_spine_bones[0]
                            desc_set = {root_sp}
                            for db in ordered:
                                pdb = parents[db]
                                if db == root_sp:
                                    par_q_s = wrot[pdb] if pdb else identity
                                    wrot[db] = (par_q_s @ local_rest[db] @ pose[db][1]).normalized()
                                elif pdb in desc_set:
                                    desc_set.add(db)
                                    wpos[db] = wpos[pdb] + wrot[pdb] @ offset[db]
                                    loc_d, rot_d = pose.get(db, (zero, identity))
                                    wrot[db] = (wrot[pdb] @ local_rest[db] @ rot_d).normalized()
                            cur_mouth = (wpos[head_b] + shift) + wrot[head_b] @ lip_local_off
                            delta_m = (best_mouth_target - cur_mouth) * w_m
                    # 2) Apply free horizontal XY (<=14cm) + strictly bounded Root Z (±6cm)
                    d_xy = Vector((delta_m.x, delta_m.y, 0.0))
                    if d_xy.length > 0.14:
                        d_xy = d_xy.normalized() * 0.14
                    d_z = max(-0.06, min(0.06, delta_m.z))
                    shift = shift + Vector((d_xy.x, d_xy.y, d_z))

            # 3b-2. Partner Hand-Hold Reach Approach (e.g. Loli+Loli / Loli+Girl duets under uniform_xy):
            #       When a dancer's shorter arms (Loli arm span is 15cm narrower than Girl!) cannot physically
            #       reach a partner's hand during a close hand-hold (<14cm in PMX), smoothly shift Root XY
            #       toward the partner hand by ONLY the reach deficit (<=8.5cm per dancer). Zero shift on Girl/Lady!
            if not in_place and partner_entries and use_contact_ik and arm_chains:
                hh_xy_raw = Vector((0.0, 0.0))
                hh_w_max = 0.0
                for tag, _side_jp, ua, fa, ha, palm_loc, pmx_wrist, pmx_f2 in arm_chains:
                    if pmx_wrist not in pmx_pose:
                        continue
                    pmx_w_p = pmx_pose[pmx_wrist][0]
                    pmx_palm_p = (pmx_w_p + pmx_pose[pmx_f2][0]) * 0.5 if pmx_f2 in pmx_pose else pmx_w_p
                    sh_pos = wpos[ua] + shift
                    reach_lim = arm_reach_len.get(tag, 0.40) * 0.94
                    palm_off_w = wrot[ha] @ palm_loc
                    for pctx in partner_entries:
                        pp_list = pctx.get('pmx_poses')
                        ef_list = pctx.get('ef_landmarks')
                        if not pp_list or not ef_list or fi >= len(pp_list) or fi >= len(ef_list):
                            continue
                        pp_f = pp_list[fi]
                        ef_f = ef_list[fi]
                        p_scale = float(pctx.get('scale', factor))
                        for otag, ojp in (('L', '左'), ('R', '右')):
                            ow_pmx = ojp + '手首'
                            oh_ef = f'Bip001_{otag}_Hand'
                            if ow_pmx not in pp_f or oh_ef not in ef_f:
                                continue
                            of2_pmx = ojp + '中指1'
                            op_w = pp_f[ow_pmx][0]
                            op_palm = (op_w + pp_f[of2_pmx][0]) * 0.5 if of2_pmx in pp_f else op_w
                            d_hh = (pmx_palm_p - op_palm).length * p_scale
                            if d_hh >= 0.16:
                                continue
                            w_hh = _smoothstep(0.16, 0.04, d_hh)
                            rel_w = (pmx_palm_p - op_palm) * p_scale
                            eh_p = ef_f[oh_ef][0]
                            of2_ef = f'Bip001_{otag}_Finger2'
                            e_opalm = (eh_p + ef_f[of2_ef][0]) * 0.5 if of2_ef in ef_f else eh_p
                            tgt_w = (e_opalm + rel_w) - palm_off_w
                            diff_3d = tgt_w - sh_pos
                            dist_3d = diff_3d.length
                            if dist_3d > reach_lim:
                                deficit = dist_3d - reach_lim
                                d_xy_v = Vector((diff_3d.x, diff_3d.y))
                                if d_xy_v.length > 1e-4:
                                    cand = d_xy_v.normalized() * min(0.085, deficit * 1.05) * w_hh
                                    if cand.length > hh_xy_raw.length:
                                        hh_xy_raw = cand
                                        hh_w_max = max(hh_w_max, w_hh)
                alpha_hh = 1.0 - (1.0 - 0.25) ** dt_30
                prev_partner_hh_xy = prev_partner_hh_xy.lerp(hh_xy_raw, alpha_hh)
                if prev_partner_hh_xy.length > 1e-4:
                    shift = shift + Vector((prev_partner_hh_xy.x, prev_partner_hh_xy.y, 0.0))

            # 3c. Stationary-Pole Root XY Adaptation (Loli / Girl / Lady cross-proportion alignment):
            #     (1) When one or both hands actively grip the stationary pole during wide spins, smoothly pull
            #         Root XY radially just enough so Endfield's shoulder stays within 94.5% arm reach of the pole.
            #     (2) Ensure pelvis/waist/chest/head stay clear of the steel pole cylinder on close wraps.
            pole_grip_info = {}
            if pole_cfg is not None and not in_place and arm_chains:
                cur_pel_q_pre = wrot.get(pelvis_b) if pelvis_b is not None else wrot.get(root)
                pole_r_jump = (
                    2.0 * math.acos(min(1.0, abs(prev_pole_raw_rot.dot(cur_pel_q_pre))))
                    if (cur_pel_q_pre is not None and prev_pole_raw_rot is not None) else 0.0
                )
                pole_cut = (
                    (prev_pole_raw_hip is not None and (desired_hip - prev_pole_raw_hip).length > 0.16)
                    or pole_r_jump > math.radians(25.0)
                )
                prev_pole_raw_hip = desired_hip.copy()
                if cur_pel_q_pre is not None:
                    prev_pole_raw_rot = cur_pel_q_pre.copy()
                if pole_cut:
                    has_prev_pole_root = False
                    prev_pole_root_xy = Vector((0.0, 0.0))
                for tag, side_jp, ua, fa, ha, _pl, pmx_wrist, pmx_f2 in arm_chains:
                    pole_grip_info[tag] = _eval_src_pole_grip(pmx_pose, side_jp, pmx_wrist, pmx_f2)

                root_xy_adj = Vector((0.0, 0.0))
                # 2 Gauss-Seidel passes over gripping arms to satisfy both shoulders simultaneously
                for _it in range(2):
                    for tag, _sjp, ua, _fa, ha, _pl, _pw, _pf2 in arm_chains:
                        w_grip, u_xy, r_pt = pole_grip_info[tag]
                        if w_grip <= 0.02 or ua not in wpos or ha not in wpos:
                            continue
                        sh_p = wpos[ua] + shift + Vector((root_xy_adj.x, root_xy_adj.y, 0.0))
                        ha_p = wpos[ha] + shift + Vector((root_xy_adj.x, root_xy_adj.y, 0.0))
                        v_hf = wrot[ha] @ arm_f2_loc[tag]
                        palm_z = (ha_p + v_hf * 0.65).z
                        tgt_w = Vector((pole_x + u_xy.x * r_pt, pole_y + u_xy.y * r_pt, palm_z)) - v_hf * 0.65
                        l_max = arm_reach_len[tag] * 0.945
                        dz = tgt_w.z - sh_p.z
                        dx_v = tgt_w.x - sh_p.x
                        dy_v = tgt_w.y - sh_p.y
                        d_xy = math.hypot(dx_v, dy_v)
                        dz_eff = min(abs(dz), l_max * 0.90)
                        max_d_xy = math.sqrt(max(0.0, l_max * l_max - dz_eff * dz_eff))
                        if d_xy > max_d_xy and d_xy > 1e-5:
                            pull = min(0.20, d_xy - max_d_xy) * w_grip
                            root_xy_adj.x += (dx_v / d_xy) * pull
                            root_xy_adj.y += (dy_v / d_xy) * pull

                # Torso / Pelvis / Head clearance outside pole cylinder
                best_tpush = Vector((0.0, 0.0))
                for tb, seg_k, pad in pole_torso_bones:
                    if tb not in wpos or tb not in wrot:
                        continue
                    tp = wpos[tb] + shift + Vector((root_xy_adj.x, root_xy_adj.y, 0.0))
                    if not (pole_z_min - 0.05 <= tp.z <= pole_z_max + 0.08):
                        continue
                    vx, vy = tp.x - pole_x, tp.y - pole_y
                    d_xy = math.hypot(vx, vy)
                    ea_q = (wrot[tb] @ inverse_rests[tb]).normalized()
                    r_ef = self_ef_radii.get(seg_k, (0.08, 0.08, 0.08))
                    if d_xy > 1e-4:
                        v_to_pole_loc = ea_q.inverted() @ Vector((-vx, -vy, 0.0))
                        r_surf = _ellipsoid_surface_r(v_to_pole_loc, r_ef, False)
                        ux_o, uy_o = vx / d_xy, vy / d_xy
                    else:
                        r_surf = r_ef[1]
                        fwd_w = ea_q @ Vector((0.0, 1.0, 0.0))
                        fl = math.hypot(fwd_w.x, fwd_w.y)
                        ux_o, uy_o = (fwd_w.x / fl, fwd_w.y / fl) if fl > 1e-4 else (0.0, 1.0)
                    r_req = pole_r + r_surf * 0.88 + pad
                    if d_xy < r_req:
                        pen = min(0.09, r_req - d_xy)
                        if pen > best_tpush.length:
                            best_tpush = Vector((ux_o * pen, uy_o * pen))
                root_xy_adj += best_tpush
                if root_xy_adj.length > 0.22:
                    root_xy_adj = root_xy_adj.normalized() * 0.22
                if has_prev_pole_root:
                    alpha_pr = 1.0 - (1.0 - 0.38) ** dt_30
                    root_xy_adj = prev_pole_root_xy.lerp(root_xy_adj, alpha_pr)
                prev_pole_root_xy = root_xy_adj.copy()
                has_prev_pole_root = True
                shift = shift + Vector((root_xy_adj.x, root_xy_adj.y, 0.0))

            par_r = parents[root]
            root_basis = (wrot[par_r] @ local_rest[root]) if par_r else local_rest[root]
            root_loc = root_basis.inverted() @ shift
            pose[root] = (root_loc, pose[root][1])
            for b in ordered:
                wpos[b] = wpos[b] + shift

        # Detect VMD scene cuts so per-arm temporal filters reset cleanly without lag!
        # Use hemisphere-invariant `2*acos(|dot|)` (NEVER `.rotation_difference().angle`, which returns ~353deg
        # when a smooth 360-deg spin crosses the quaternion sign hemisphere, causing false cut resets!).
        is_scene_cut = False
        cur_pel_p = wpos.get(pelvis_b) if pelvis_b is not None else (wpos.get(root) if root is not None else None)
        cur_pel_q = wrot.get(pelvis_b) if pelvis_b is not None else (wrot.get(root) if root is not None else None)
        if cur_pel_p is not None and prev_pelvis_pos is not None:
            p_jump = (cur_pel_p - prev_pelvis_pos).length
            r_jump = (
                2.0 * math.acos(min(1.0, abs(prev_pelvis_rot.dot(cur_pel_q))))
                if (cur_pel_q is not None and prev_pelvis_rot is not None) else 0.0
            )
            if p_jump > 0.16 or r_jump > math.radians(25.0):
                is_scene_cut = True
        if is_scene_cut:
            previous_twists.clear()
            prev_twist_out.clear()
            prev_leg_dbeta.clear()
            prev_leg_weff.clear()
            prev_arm_pole.clear()
            prev_5a_delta.clear()
            prev_5c_push.clear()
            prev_5c_bias.clear()
            prev_5b_delta.clear()
            prev_5d_uatw_out.clear()
            prev_5d_uatw.clear()
            prev_5d_hroll.clear()
            prev_5d_flex.clear()
            prev_pole_phi.clear()
            prev_pole_w.clear()
        if cur_pel_p is not None:
            prev_pelvis_pos = cur_pel_p.copy()
        if cur_pel_q is not None:
            prev_pelvis_rot = cur_pel_q.copy()

        # 4. Strict 1-DOF Anatomical Sagittal Foot Grounding + Seated/Bed-Edge Anti-Sinking!
        #    (a) On standing floor scenes (`abs(scene_z_offset) < 0.16`), extends bent knees (or bends slightly
        #        if Lady sunk below Z=0) strictly around `Bip001_{L|R}_Calf` local +Y hinge while keeping
        #        `Bip001_Pelvis` 100.000% locked (preserving 3x3 cross-body alignment!).
        #    (b) For short `Loli` still floating at full knee extension on mixed-height standing pairings,
        #        adds smooth natural 1-DOF tiptoe plantarflexion (<=34 deg).
        #    (c) For taller `Lady` / `Girl` whose feet sink below Z=0 on seated/kneeling/bed-edge scenes,
        #        smoothly flexes the 1-DOF knee hinge upward so toes never bury underground!
        if (not in_place) and comp.foot_ground_clamp and leg_chains and abs(comp.scene_z_offset) < 0.20:
            hinge_y = Vector((0.0, 1.0, 0.0))
            for _tag_l, th, ca, fo, to, toe_loc, rest_toe_z, pmx_ank in leg_chains:
                if th not in wpos or ca not in wpos or fo not in wpos or pmx_ank not in pmx_pose:
                    continue
                pmx_ank_above = (pmx_pose[pmx_ank][0].z - pmx_rest_ank_z) * factor
                hip_above_ank = wpos[th].z - wpos[fo].z
                hip_above_knee = wpos[th].z - wpos[ca].z
                knee_above_ank = wpos[ca].z - wpos[fo].z
                w_gnd = 0.0
                if abs(comp.scene_z_offset) < 0.16:
                    w_gnd = (
                        _smoothstep(0.110, 0.015, pmx_ank_above)
                        * _smoothstep(0.36, 0.54, hip_above_ank)
                        * _smoothstep(0.18, 0.30, hip_above_knee)
                        * _smoothstep(0.14, 0.26, knee_above_ank)
                    )
                p_hip = wpos[th]
                p_knee = wpos[ca]
                p_ank = wpos[fo]
                p_toe = p_ank + (wrot[fo] @ toe_loc)
                dz = max(-0.24, min(0.14, rest_toe_z - p_toe.z))
                # Step 4c: Seated / bed-edge / kneeling anti-sinking weight (only lifts sunk feet UP, never pulls down!)
                w_sink = 0.0
                if dz > 0.012 and w_gnd < 0.99:
                    w_sink = (
                        (1.0 - w_gnd)
                        * _smoothstep(0.012, 0.036, dz)
                        * _smoothstep(0.14, 0.28, hip_above_ank)
                        * _smoothstep(0.06, 0.16, knee_above_ank)
                    )
                w_eff_raw = max(w_gnd * _smoothstep(0.008, 0.028, abs(dz)), w_sink)
                v_th = p_knee - p_hip
                v_ca = p_ank - p_knee
                l1 = v_th.length
                l2 = v_ca.length
                v_cur_leg = p_ank - p_hip
                p_ank_tgt = Vector((p_ank.x, p_ank.y, p_ank.z + dz))
                v_tgt = p_ank_tgt - p_hip
                d_tgt = v_tgt.length
                if w_eff_raw > 1e-4 and min(l1, l2) >= 0.05 and d_tgt >= 0.05 and v_cur_leg.length >= 0.05:
                    min_d = abs(l1 - l2) + 0.06
                    max_d = (l1 + l2) * 0.994
                    d_clamped = max(min_d, min(max_d, d_tgt))
                    cos_ext = max(-1.0, min(1.0, (l1 * l1 + l2 * l2 - d_clamped * d_clamped) / (2.0 * l1 * l2)))
                    beta_new = math.pi - math.acos(cos_ext)
                    beta_cur = math.acos(max(-1.0, min(1.0, (v_th / l1).dot(v_ca / l2))))
                    raw_d_beta = (beta_new - beta_cur) * w_eff_raw
                else:
                    raw_d_beta = 0.0
                    w_eff_raw = 0.0

                # Smooth rate-limited knee grounding delta (dt-scaled so 60fps matches 30fps time constants!)
                prev_db = prev_leg_dbeta.get(_tag_l)
                prev_we = prev_leg_weff.get(_tag_l)
                max_kb_step = math.radians(7.5) * dt_30
                alpha_leg = 1.0 - (1.0 - 0.55) ** dt_30
                max_we_step = 0.35 * dt_30
                if prev_db is not None:
                    step_db = (raw_d_beta - prev_db) * alpha_leg
                    d_beta = prev_db + max(-max_kb_step, min(max_kb_step, step_db))
                    w_eff = prev_we + max(-max_we_step, min(max_we_step, (w_eff_raw - prev_we) * alpha_leg))
                else:
                    d_beta = raw_d_beta
                    w_eff = w_eff_raw
                prev_leg_dbeta[_tag_l] = d_beta
                prev_leg_weff[_tag_l] = w_eff
                if abs(d_beta) <= 1e-5 and w_eff <= 1e-4:
                    continue
                if min(l1, l2) < 0.05 or d_tgt < 0.05 or v_cur_leg.length < 0.05:
                    continue
                # Step 4a: Pure 1-DOF knee hinge adjustment around Calf local +Y (0.0 deg axial twist!)
                q_ca_delta = (pose[ca][1] @ Quaternion(hinge_y, d_beta)).normalized()
                q_ca_mid = (wrot[th] @ local_rest[ca] @ q_ca_delta).normalized()
                v_leg_mid = v_th + (q_ca_mid @ offset[fo])
                v_goal_dir = v_cur_leg.lerp(v_tgt, w_eff)
                if v_leg_mid.length_squared > 1e-8 and v_goal_dir.length_squared > 1e-8:
                    dq_th = v_leg_mid.normalized().rotation_difference(v_goal_dir.normalized())
                    q_th_new = (dq_th @ wrot[th]).normalized()
                else:
                    q_th_new = wrot[th]
                par_th_q = wrot[parents[th]] if parents[th] else identity
                pose[th] = (zero, ((par_th_q @ local_rest[th]).inverted() @ q_th_new).normalized())
                pose[ca] = (zero, q_ca_delta)
                wrot[th] = q_th_new
                wpos[ca] = wpos[th] + (q_th_new @ offset[ca])
                wrot[ca] = (q_th_new @ local_rest[ca] @ q_ca_delta).normalized()
                wpos[fo] = wpos[ca] + (wrot[ca] @ offset[fo])
                # Keep Foot world orientation planted flat on floor (zero ankle roll/twist!)
                q_fo_world = wrot[fo]
                q_fo_delta = ((wrot[ca] @ local_rest[fo]).inverted() @ q_fo_world).normalized()
                # Step 4b: Smooth natural 1-DOF tiptoe plantarflexion (<=34 deg around Foot +Y) for short Loli still floating
                rem_float = (wpos[fo] + (q_fo_world @ toe_loc)).z - rest_toe_z
                tip_rad = 0.0
                if rem_float > 0.012 and w_gnd > 1e-4:
                    tip_rad = min(math.radians(34.0), (rem_float / 0.110) * math.radians(34.0)) * w_gnd * _smoothstep(0.012, 0.040, rem_float)
                    if tip_rad > 1e-4:
                        q_fo_delta = (q_fo_delta @ Quaternion(hinge_y, tip_rad)).normalized()
                pose[fo] = (zero, q_fo_delta)
                wrot[fo] = (wrot[ca] @ local_rest[fo] @ q_fo_delta).normalized()
                if to is not None and to in pose and to in wrot:
                    if tip_rad > 1e-4:
                        q_to_delta = (pose[to][1] @ Quaternion(hinge_y, -tip_rad * 0.85)).normalized()
                        pose[to] = (zero, q_to_delta)
                    wpos[to] = wpos[fo] + (wrot[fo] @ offset[to])
                    wrot[to] = (wrot[fo] @ local_rest[to] @ pose[to][1]).normalized()

        # 5. Measured-Mesh-Surface Segment Contact IK + Smooth Anti-Penetration Guard!
        #    Projects palm centers onto ALL 12 anatomical segments (partner & self: head/chest/waist/pelvis/
        #    uparm/forearm/thigh/calf + partner hands + dick shaft + floor support), remapping signed surface
        #    clearance from measured source PMX radii onto measured Endfield radii (fixes BOTH empty-air
        #    "虚空接触" AND hand/forearm clipping across Loli/Girl/Lady/Male!).
        if use_contact_ik and arm_chains:
            lm_w_scale = min(1.0, max(0.0, float(comp.landmark_weight)))
            PALM_HALF_THICK = 0.014

            def _apply_arm_ik(tag_arm, ua, fa, ha, tgt_hand, w_ik, pole_bias=None):
                fb_pole = (wrot[ua] @ inverse_rests[ua]) @ Vector((0.0, 1.0, 0.0))
                res_arm = _solve_two_bone_ik_pole(
                    wpos[ua], wpos[fa], wpos[ha], tgt_hand, wrot[ua], wrot[fa],
                    w_ik, fb_pole, pole_bias=pole_bias, prev_pole=prev_arm_pole.get(tag_arm))
                if res_arm is None:
                    return False
                q_ua, q_fa = res_arm
                par_ua_q = wrot[parents[ua]] if parents[ua] else identity
                pose[ua] = (zero, ((par_ua_q @ local_rest[ua]).inverted() @ q_ua).normalized())
                pose[fa] = (zero, ((q_ua @ local_rest[fa]).inverted() @ q_fa).normalized())
                pose[ha] = (zero, ((q_fa @ local_rest[ha]).inverted() @ wrot[ha]).normalized())
                wrot[ua] = q_ua
                wrot[fa] = q_fa
                wpos[fa] = wpos[ua] + q_ua @ offset[fa]
                wpos[ha] = wpos[fa] + q_fa @ offset[ha]
                return True

            # Precompute active partner & self segment tuples for this frame (reused by both Contact IK & Anti-Pen!)
            partner_segs_frame = []
            for pctx in partner_entries:
                pp_list = pctx.get('pmx_poses')
                ef_list = pctx.get('ef_landmarks')
                if not pp_list or not ef_list or fi >= len(pp_list) or fi >= len(ef_list):
                    continue
                pp_f = pp_list[fi]
                ef_f = ef_list[fi]
                p_scale = float(pctx.get('scale', factor))
                p_ef_radii = pctx.get('ef_radii') or _EF_PROFILE_RADII['girl']
                p_src_pmx = pctx.get('source_pmx')
                p_pmx_radii = getattr(p_src_pmx, 'segment_radii', {}) if p_src_pmx is not None else {}
                for seg_key, pmx_a, pmx_b, ef_a, ef_b, is_arm, t_min, t_max, hl_pmx, hl_ef in _BODY_SEG_SPECS:
                    if ef_a not in ef_f or pmx_a not in pp_f:
                        continue
                    pa_p, pa_q = pp_f[pmx_a]
                    ea_p, ea_q = ef_f[ef_a]
                    if seg_key == 'pelvis':
                        # Real pelvis runs from hipMid (0.5*(L+R thigh)) UPWARD to waist (下半身 / Bip001_Spine)!
                        if '左足' in pp_f and '右足' in pp_f:
                            pa_p = (pp_f['左足'][0] + pp_f['右足'][0]) * 0.5
                            pb_p = pp_f[pmx_a][0]
                        else:
                            pb_p = pa_p + pa_q @ Vector((0.0, 0.0, 1.0))
                        if 'Bip001_L_Thigh' in ef_f and 'Bip001_R_Thigh' in ef_f and ef_b in ef_f:
                            ea_p = (ef_f['Bip001_L_Thigh'][0] + ef_f['Bip001_R_Thigh'][0]) * 0.5
                            eb_p = ef_f[ef_b][0]
                        else:
                            eb_p = ea_p + ea_q @ Vector((0.0, 0.0, 0.09))
                    elif pmx_b is None:
                        pb_p = pa_p + pa_q @ Vector((0.0, 0.0, hl_pmx))
                        eb_p = ea_p + ea_q @ Vector((0.0, 0.0, hl_ef))
                    else:
                        if ef_b not in ef_f or pmx_b not in pp_f:
                            continue
                        pb_p = pp_f[pmx_b][0]
                        eb_p = ef_f[ef_b][0]
                    r_ef = p_ef_radii.get(seg_key, (0.07, 0.07, 0.07))
                    r_pmx_raw = p_pmx_radii.get(seg_key)
                    r_pmx_m = (r_pmx_raw[0] * p_scale, r_pmx_raw[1] * p_scale, r_pmx_raw[2] * p_scale) if r_pmx_raw else r_ef
                    partner_segs_frame.append((
                        seg_key, pa_p, pb_p, pa_q, pa_q.inverted(), ea_p, eb_p, ea_q, ea_q.inverted(),
                        is_arm, t_min, t_max, p_scale, r_pmx_m, r_ef, max(r_pmx_m), max(r_ef),
                    ))
                # Partner Dick shaft segment (full animated 20.5cm Maran_Pelvis shaft with fallback!)
                if 'Dick' in ef_f and 'Dick_tip' in ef_f:
                    dseg = _extract_pmx_dick_segment(pp_f, p_scale)
                    if dseg is not None:
                        pa_p, pb_p, pa_q = dseg
                        ea_p, ea_q = ef_f['Dick']
                        eb_p = ef_f['Dick_tip'][0]
                        partner_segs_frame.append((
                            'dick', pa_p, pb_p, pa_q, pa_q.inverted(), ea_p, eb_p, ea_q, ea_q.inverted(),
                            False, -0.10, 1.35, p_scale, (0.024, 0.024, 0.024), (0.022, 0.022, 0.022), 0.024, 0.022,
                        ))

            self_segs_frame = []
            for seg_key, pmx_a, pmx_b, ba_ef, bb_ef, is_arm, t_min, t_max, hl_pmx, hl_ef, r_pmx_m, r_ef in self_seg_specs:
                if pmx_a not in pmx_pose:
                    continue
                pa_p, pa_q = pmx_pose[pmx_a]
                ea_p = wpos[ba_ef]
                ea_q = (wrot[ba_ef] @ inverse_rests[ba_ef]).normalized()
                if seg_key == 'pelvis':
                    if '左足' in pmx_pose and '右足' in pmx_pose:
                        pa_p = (pmx_pose['左足'][0] + pmx_pose['右足'][0]) * 0.5
                        pb_p = pmx_pose[pmx_a][0]
                    else:
                        pb_p = pa_p + pa_q @ Vector((0.0, 0.0, 1.0))
                    if l_thigh_b in wpos and r_thigh_b in wpos and bb_ef is not None:
                        ea_p = (wpos[l_thigh_b] + wpos[r_thigh_b]) * 0.5
                        eb_p = wpos[bb_ef]
                    else:
                        eb_p = ea_p + ea_q @ Vector((0.0, 0.0, 0.09))
                elif pmx_b is None:
                    pb_p = pa_p + pa_q @ Vector((0.0, 0.0, hl_pmx))
                    eb_p = ea_p + ea_q @ Vector((0.0, 0.0, hl_ef))
                else:
                    if pmx_b not in pmx_pose:
                        continue
                    pb_p = pmx_pose[pmx_b][0]
                    eb_p = wpos[bb_ef]
                self_segs_frame.append((
                    seg_key, pa_p, pb_p, pa_q, pa_q.inverted(), ea_p, eb_p, ea_q, ea_q.inverted(),
                    is_arm, t_min, t_max, factor, r_pmx_m, r_ef, max(r_pmx_m), max(r_ef),
                ))
            # Include Male actor's OWN animated Maran_Pelvis shaft in self_segs_frame so self hand-on-Dick
            # scenes (e.g. PTJ02_Day_2_Review_2_Rin, PTJ02_Day_3_Review_Rin, PTJ02_Day_3_Review_Izumi_V2)
            # snap Male1's own hands accurately onto his animated soft-body!
            if self_dick_local is not None and fi < len(self_dick_local) and pelvis_b is not None and pelvis_b in wpos:
                dseg_self = _extract_pmx_dick_segment(pmx_pose, factor)
                if dseg_self is not None:
                    pa_p, pb_p, pa_q = dseg_self
                    pel_delta = (wrot[pelvis_b] @ inverse_rests[pelvis_b]).normalized()
                    base_b, tip_b = self_dick_local[fi]
                    ea_p = wpos[pelvis_b] + (pel_delta @ base_b)
                    eb_p = wpos[pelvis_b] + (pel_delta @ tip_b)
                    self_segs_frame.append((
                        'dick', pa_p, pb_p, pa_q, pa_q.inverted(), ea_p, eb_p, pel_delta, pel_delta.inverted(),
                        False, -0.10, 1.35, factor, (0.024, 0.024, 0.024), (0.022, 0.022, 0.022), 0.024, 0.022,
                    ))

            # Pass 5a: Surface-mapped segment contact + partner hand-to-hand + floor contact per arm
            hand_on_dick_tags: set[str] = set()
            for tag, side_jp, ua, fa, ha, palm_loc, pmx_wrist, pmx_f2 in arm_chains:
                if pmx_wrist not in pmx_pose:
                    continue
                pmx_w_pos = pmx_pose[pmx_wrist][0]
                pmx_f2_pos = pmx_pose[pmx_f2][0] if pmx_f2 in pmx_pose else pmx_w_pos
                pmx_palm_pos = (pmx_w_pos + pmx_f2_pos) * 0.5
                palm_off_w = wrot[ha] @ palm_loc

                w_sum = 0.0
                tgt_acc = Vector((0.0, 0.0, 0.0))
                max_w = 0.0
                own_arm_prefix = tag.lower() + '_'

                def _eval_seg_contact(seg_tuple, max_surf_d: float, prio_mult: float):
                    nonlocal w_sum, tgt_acc, max_w
                    (seg_key, pa_p, pb_p, pa_q, pa_q_inv, ea_p, eb_p, ea_q, _ea_q_inv,
                     is_arm, t_min, t_max, sc, r_pmx_m, r_ef, max_r_pmx, _max_r_ef) = seg_tuple
                    dx, dy, dz, d2_pmx, t_seg = _closest_seg_delta(pmx_palm_pos, pa_p, pb_p, t_min, t_max)
                    # Zero-alloc bounding-sphere early-out skips ~85% of ellipsoid & quat transforms!
                    lim_pmx = (max_surf_d + max_r_pmx) / sc
                    if d2_pmx >= lim_pmx * lim_pmx:
                        return
                    r_pmx_dist_m = math.sqrt(d2_pmx) * sc
                    v_pmx = Vector((dx, dy, dz))
                    v_loc = pa_q_inv @ v_pmx
                    r_surf_pmx = _ellipsoid_surface_r(v_loc, r_pmx_m, is_arm)
                    d_surf_pmx = r_pmx_dist_m - r_surf_pmx
                    if d_surf_pmx >= max_surf_d or d_surf_pmx < -0.075:
                        return
                    w_seg = (
                        _smoothstep(max_surf_d, 0.010, max(0.0, d_surf_pmx))
                        * _smoothstep(-0.075, -0.030, d_surf_pmx)
                        * prio_mult
                    )
                    if w_seg <= 1e-4:
                        return
                    if seg_key == 'dick' and w_seg > 0.25:
                        hand_on_dick_tags.add(tag)
                    t_ef = max(0.08, min(0.92, t_seg)) if seg_key == 'dick' else t_seg
                    c_ef = ea_p + (eb_p - ea_p) * t_ef
                    r_surf_ef = _ellipsoid_surface_r(v_loc, r_ef, is_arm)
                    if v_pmx.length_squared > 1e-10:
                        if is_arm or seg_key == 'dick':
                            # Arms (A-pose vs T-pose) and Dick shafts (different PMX bone roll) differ in rest roll:
                            # transport radial direction via exact world segment-axis alignment (zero roll drift!).
                            u_pmx = pb_p - pa_p
                            u_ef = eb_p - ea_p
                            if u_pmx.length_squared > 1e-10 and u_ef.length_squared > 1e-10:
                                q_seg_align = u_pmx.normalized().rotation_difference(u_ef.normalized())
                                dir_ef = (q_seg_align @ v_pmx).normalized()
                            else:
                                dir_ef = v_pmx.normalized()
                        else:
                            dir_ef = (ea_q @ v_loc).normalized()
                    else:
                        dir_ef = (ea_q @ Vector((0.0, -1.0, 0.0))).normalized()
                    if seg_key == 'dick':
                        tgt_clear = max(0.008, min(0.018, d_surf_pmx + 0.006))
                    elif d_surf_pmx < PALM_HALF_THICK:
                        tgt_clear = max(0.012, PALM_HALF_THICK + 0.35 * max(0.0, d_surf_pmx))
                    else:
                        tgt_clear = d_surf_pmx
                    tgt_palm = c_ef + dir_ef * (r_surf_ef + tgt_clear)
                    tgt_wrist = tgt_palm - palm_off_w
                    w2 = w_seg * w_seg
                    tgt_acc += tgt_wrist * w2
                    w_sum += w2
                    if w_seg > max_w:
                        max_w = w_seg

                # 5a-1: Partner body segments (all 12 body segments + Dick shaft)
                for seg_t in partner_segs_frame:
                    if seg_t[0] == 'dick':
                        _eval_seg_contact(seg_t, 0.110, 1.45)
                    else:
                        _eval_seg_contact(seg_t, 0.072, 1.0)

                # 5a-2: Partner hand-to-hand / wrist clasping (e.g. holding hands!)
                for pctx in partner_entries:
                    pp_list = pctx.get('pmx_poses')
                    ef_list = pctx.get('ef_landmarks')
                    if not pp_list or not ef_list or fi >= len(pp_list) or fi >= len(ef_list):
                        continue
                    pp_f = pp_list[fi]
                    ef_f = ef_list[fi]
                    p_scale = float(pctx.get('scale', factor))
                    for otag, ojp in (('L', '左'), ('R', '右')):
                        ow_pmx = ojp + '手首'
                        oh_ef = f'Bip001_{otag}_Hand'
                        if ow_pmx not in pp_f or oh_ef not in ef_f:
                            continue
                        of2_pmx = ojp + '中指1'
                        op_w, op_q = pp_f[ow_pmx]
                        op_palm = (op_w + pp_f[of2_pmx][0]) * 0.5 if of2_pmx in pp_f else op_w
                        d_hh = (pmx_palm_pos - op_palm).length * p_scale
                        if d_hh >= 0.14:
                            continue
                        w_hh = _smoothstep(0.14, 0.025, d_hh)
                        if w_hh <= 1e-4:
                            continue
                        # Transport partner hand->hand offset using world palm-forward alignment (A-pose vs T-pose invariant!)
                        rel_w = (pmx_palm_pos - op_palm) * p_scale
                        eh_p, eh_q = ef_f[oh_ef]
                        of2_ef = f'Bip001_{otag}_Finger2'
                        e_opalm = (eh_p + ef_f[of2_ef][0]) * 0.5 if of2_ef in ef_f else eh_p
                        if of2_pmx in pp_f and of2_ef in ef_f:
                            pfwd = pp_f[of2_pmx][0] - op_w
                            efwd = ef_f[of2_ef][0] - eh_p
                            if pfwd.length_squared > 1e-10 and efwd.length_squared > 1e-10:
                                rel_w = pfwd.normalized().rotation_difference(efwd.normalized()) @ rel_w
                        if rel_w.length < 0.026 and rel_w.length_squared > 1e-10:
                            rel_w = rel_w.normalized() * 0.026
                        tgt_wrist = (e_opalm + rel_w) - palm_off_w
                        w2 = w_hh * w_hh
                        tgt_acc += tgt_wrist * w2
                        w_sum += w2
                        if w_hh > max_w:
                            max_w = w_hh

                # 5a-3: Self-body segments (head, chest, waist, pelvis, thighs, calves, opposite arm + self Dick!)
                for seg_t in self_segs_frame:
                    sk = seg_t[0]
                    if sk.startswith(own_arm_prefix) and ('arm' in sk):
                        continue
                    if sk == 'dick':
                        _eval_seg_contact(seg_t, 0.110, 1.45)
                    else:
                        _eval_seg_contact(seg_t, 0.056, 0.88)

                # 5a-4: Floor/ground hand support (only when not strongly touching body/partner, e.g. hands planted on floor!)
                if max_w < 0.35 and abs(comp.scene_z_offset) < 0.15:
                    pmx_palm_z_m = pmx_palm_pos.z * factor
                    if -0.04 <= pmx_palm_z_m <= 0.045:
                        w_fl = _smoothstep(0.045, 0.012, max(0.0, pmx_palm_z_m)) * 0.82 * (1.0 - max_w)
                        if w_fl > 1e-4:
                            cur_palm = wpos[ha] + palm_off_w
                            tgt_palm_z = scene_shift.z + max(0.016, pmx_palm_z_m)
                            tgt_wrist = Vector((wpos[ha].x, wpos[ha].y, wpos[ha].z + (tgt_palm_z - cur_palm.z)))
                            w2 = w_fl * w_fl
                            tgt_acc += tgt_wrist * w2
                            w_sum += w2
                            if w_fl > max_w:
                                max_w = w_fl

                if w_sum > 1e-6 and max_w > 1e-4:
                    tgt_hand = tgt_acc / w_sum
                    fk_delta = tgt_hand - wpos[ha]
                    if fk_delta.length > 0.28:
                        fk_delta = fk_delta.normalized() * 0.28
                    raw_5a_delta = fk_delta * (min(1.0, max_w) * lm_w_scale)
                else:
                    raw_5a_delta = zero.copy()

                # Rate-limited EMA on the Pass 5a correction delta (dt-scaled for 30/60fps parity!)
                if tag in prev_5a_delta:
                    p5a = prev_5a_delta[tag]
                    alpha_5a = 1.0 - (1.0 - 0.42) ** dt_30
                    max_5a_step = 0.024 * dt_30
                    cand_5a = p5a.lerp(raw_5a_delta, alpha_5a)
                    diff_5a = cand_5a - p5a
                    if diff_5a.length > max_5a_step:
                        cand_5a = p5a + diff_5a.normalized() * max_5a_step
                    sm_5a = cand_5a
                else:
                    sm_5a = raw_5a_delta
                if sm_5a.length_squared < 1e-8:
                    sm_5a = zero.copy()
                prev_5a_delta[tag] = sm_5a
                if sm_5a.length > 0.0005:
                    w_5a_ik = _smoothstep(0.0005, 0.008, sm_5a.length)
                    _apply_arm_ik(tag, ua, fa, ha, wpos[ha] + sm_5a, w_5a_ik)

            # Pre-check PMX two-hand clapping/clasping/fingertip proximity across palm, knuckle (f2), and wrist
            # so Pass 5c pushes close hand pairs symmetrically outside the chest BEFORE Pass 5b locks exact 3D alignment!
            clap_dv_pmx = None
            clap_f2_dv_pmx = None
            clap_w_dv_pmx = None
            clap_d_pmx = 999.0
            clap_min_d_pmx = 999.0
            if len(arm_chains) == 2:
                _tl, _jpl, _ual, _fal, _hal, _plocl, pw_l, pf2_l = arm_chains[0]
                _tr, _jpr, _uar, _far, _har, _plocr, pw_r, pf2_r = arm_chains[1]
                if pw_l in pmx_pose and pw_r in pmx_pose:
                    pw_lp, pw_rp = pmx_pose[pw_l][0], pmx_pose[pw_r][0]
                    pf2_lp = pmx_pose[pf2_l][0] if pf2_l in pmx_pose else pw_lp
                    pf2_rp = pmx_pose[pf2_r][0] if pf2_r in pmx_pose else pw_rp
                    pp_l = (pw_lp + pf2_lp) * 0.5
                    pp_r = (pw_rp + pf2_rp) * 0.5
                    clap_dv_pmx = (pp_l - pp_r) * factor
                    clap_f2_dv_pmx = (pf2_lp - pf2_rp) * factor
                    clap_w_dv_pmx = (pw_lp - pw_rp) * factor
                    clap_d_pmx = clap_dv_pmx.length
                    clap_min_d_pmx = min(clap_d_pmx, clap_f2_dv_pmx.length, clap_w_dv_pmx.length)

            # Pass 5c: Smooth C1 Post-IK Anti-Penetration + Temporally Filtered Elbow Clearing (BEFORE Pass 5b!)
            #    Uses continuous smoothstep ramps + dt-scaled temporal EMA; shares chest-clearance push across
            #    clapping hand pairs so Pass 5c never pries clapped hands apart!
            antipen_obs = (
                [(seg_t, True) for seg_t in partner_segs_frame if seg_t[0] in _SOLID_ANTIPEN_SEGS] +
                [(seg_t, False) for seg_t in self_segs_frame if seg_t[0] in _SELF_ANTIPEN_SEGS]
            )
            if antipen_obs:
                arm_5c_raw = []
                for arm_entry in arm_chains:
                    tag, side_jp, ua, fa, ha, palm_loc, pmx_wrist, pmx_f2 = arm_entry
                    if pmx_wrist not in pmx_pose:
                        arm_5c_raw.append((arm_entry, zero.copy(), zero.copy()))
                        continue
                    pmx_w_p = pmx_pose[pmx_wrist][0]
                    pmx_f2_p = pmx_pose[pmx_f2][0] if pmx_f2 in pmx_pose else pmx_w_p
                    pmx_palm_p = (pmx_w_p + pmx_f2_p) * 0.5
                    pmx_el_p = pmx_pose.get(side_jp + 'ひじ', (pmx_w_p,))[0]
                    palm_off_w = wrot[ha] @ palm_loc
                    ef_palm = wpos[ha] + palm_off_w
                    ef_wrist = wpos[ha]
                    ef_elbow = wpos[fa]
                    ef_midfa = (ef_elbow + ef_wrist) * 0.5

                    best_push = Vector((0.0, 0.0, 0.0))
                    best_push_len = 0.0
                    pole_bias = Vector((0.0, 0.0, 0.0))

                    for seg_t, is_partner in antipen_obs:
                        (seg_key, pa_p, pb_p, _pa_q, pa_q_inv, ea_p, eb_p, ea_q, ea_q_inv,
                         is_arm, t_min, t_max, sc, r_pmx_m, r_ef, _max_r_pmx, max_r_ef) = seg_t
                        # Never push a hand away from the pelvis while it is actively gripping Dick!
                        if tag in hand_on_dick_tags and seg_key == 'pelvis':
                            continue
                        for ef_pt, pmx_pt, min_clr in ((ef_palm, pmx_palm_p, 0.015), (ef_wrist, pmx_w_p, 0.018)):
                            dx, dy, dz, d2_ef, _t_ef = _closest_seg_delta(ef_pt, ea_p, eb_p, t_min, t_max)
                            lim_ef = min_clr + max_r_ef
                            if d2_ef >= lim_ef * lim_ef:
                                continue
                            r_ef_d = math.sqrt(d2_ef)
                            v_ef = Vector((dx, dy, dz))
                            v_loc_ef = ea_q_inv @ v_ef
                            r_surf_ef = _ellipsoid_surface_r(v_loc_ef, r_ef, is_arm)
                            d_surf_ef = r_ef_d - r_surf_ef
                            if d_surf_ef >= min_clr:
                                continue
                            pdx, pdy, pdz, pd2, _t_p = _closest_seg_delta(pmx_pt, pa_p, pb_p, t_min, t_max)
                            v_pmx = Vector((pdx, pdy, pdz))
                            r_surf_pmx = _ellipsoid_surface_r(pa_q_inv @ v_pmx, r_pmx_m, is_arm)
                            d_surf_pmx = math.sqrt(pd2) * sc - r_surf_pmx
                            w_rel = _smoothstep(0.004, 0.024, d_surf_pmx - d_surf_ef)
                            w_abs = _smoothstep(0.006, -0.012, d_surf_ef) if seg_key in ('chest', 'waist', 'pelvis', 'head') else 0.0
                            w_gap = max(w_rel, w_abs)
                            if w_gap <= 1e-4:
                                continue
                            tgt_clr = max(0.014, min(min_clr, max(0.012, d_surf_pmx))) if w_abs >= w_rel else min(min_clr, max(0.008, d_surf_pmx))
                            pen = (tgt_clr - d_surf_ef) * w_gap
                            if pen > best_push_len:
                                out_dir = v_ef.normalized() if r_ef_d > 1e-5 else (ea_q @ Vector((0.0, -1.0, 0.0))).normalized()
                                best_push = out_dir * min(0.11, pen)
                                best_push_len = pen

                        if is_partner or seg_key in ('chest', 'waist', 'head'):
                            lim_arm_sq = (0.028 + max_r_ef) ** 2
                            for ef_arm_pt, pmx_arm_pt in ((ef_midfa, (pmx_el_p + pmx_w_p) * 0.5), (ef_elbow, pmx_el_p)):
                                dx, dy, dz, d2_ef, _t_ef = _closest_seg_delta(ef_arm_pt, ea_p, eb_p, t_min, t_max)
                                if d2_ef >= lim_arm_sq or d2_ef <= 1e-10:
                                    continue
                                r_ef_d = math.sqrt(d2_ef)
                                v_ef = Vector((dx, dy, dz))
                                r_surf_ef = _ellipsoid_surface_r(ea_q_inv @ v_ef, r_ef, is_arm)
                                d_surf_ef = r_ef_d - r_surf_ef
                                if d_surf_ef < 0.028:
                                    pdx, pdy, pdz, pd2, _ = _closest_seg_delta(pmx_arm_pt, pa_p, pb_p, t_min, t_max)
                                    v_pmx = Vector((pdx, pdy, pdz))
                                    d_surf_pmx = math.sqrt(pd2) * sc - _ellipsoid_surface_r(pa_q_inv @ v_pmx, r_pmx_m, is_arm)
                                    w_clr = _smoothstep(0.028, 0.002, d_surf_ef) * _smoothstep(0.004, 0.024, d_surf_pmx - d_surf_ef)
                                    if w_clr > 1e-4:
                                        pole_bias += (v_ef / r_ef_d) * (0.60 * w_clr)

                    if pole_bias.length > 0.72:
                        pole_bias = pole_bias.normalized() * 0.72
                    arm_5c_raw.append((arm_entry, best_push, pole_bias))

                # Symmetric shared chest-clearance push when hands are clapping/clasping/touching in source PMX
                if clap_min_d_pmx < 0.22 and len(arm_5c_raw) == 2:
                    w_sym = _smoothstep(0.22, 0.08, clap_min_d_pmx)
                    p0, p1 = arm_5c_raw[0][1], arm_5c_raw[1][1]
                    if p0.length > 1e-5 and p1.length > 1e-5 and p0.dot(p1) > 0.0:
                        avg_dir = (p0 + p1).normalized()
                        shared_p = avg_dir * max(p0.dot(avg_dir), p1.dot(avg_dir))
                    else:
                        shared_p = p0 if p0.length >= p1.length else p1
                    arm_5c_raw[0] = (arm_5c_raw[0][0], p0.lerp(shared_p, w_sym), arm_5c_raw[0][2])
                    arm_5c_raw[1] = (arm_5c_raw[1][0], p1.lerp(shared_p, w_sym), arm_5c_raw[1][2])

                alpha_5c_p = 1.0 - (1.0 - 0.30) ** dt_30
                alpha_5c_b = 1.0 - (1.0 - 0.22) ** dt_30
                for arm_entry, best_push, pole_bias in arm_5c_raw:
                    tag, _side_jp, ua, fa, ha, _palm_loc, _pmx_wrist, _pmx_f2 = arm_entry
                    sm_push = prev_5c_push.get(tag, zero).lerp(best_push, alpha_5c_p) if tag in prev_5c_push else best_push
                    sm_bias = prev_5c_bias.get(tag, zero).lerp(pole_bias, alpha_5c_b) if tag in prev_5c_bias else pole_bias
                    if sm_push.length_squared < 1e-8:
                        sm_push = zero.copy()
                    if sm_bias.length_squared < 1e-6:
                        sm_bias = zero.copy()
                    prev_5c_push[tag] = sm_push
                    prev_5c_bias[tag] = sm_bias

                    w_5c = max(
                        _smoothstep(0.0008, 0.018, sm_push.length),
                        _smoothstep(0.015, 0.32, sm_bias.length),
                    ) * 0.88 * lm_w_scale
                    if w_5c > 1e-4:
                        _apply_arm_ik(tag, ua, fa, ha, wpos[ha] + sm_push, w_5c,
                                      pole_bias=sm_bias if sm_bias.length_squared > 1e-5 else None)

            # Pass 5b: Unified C1-Continuous Bimanual Hand Alignment + Mesh-Calibrated 合掌 Anti-Clipping (AFTER Pass 5c!)
            #    Strictly translation-only via Arm IK — NEVER mutates wrot[Hand] or ANY Finger0..42 bone!
            #    (1) Smoothly blends palm/knuckle/wrist anchors (zero discrete anchor-switch pops) over [0.28m -> 0.08m]
            #        using real measured Endfield Loli/Girl/Lady/Male LOD0 hand thickness (24/32/29mm, never 18-20mm!).
            #    (2) On facing-palm 合掌 (gated continuously by face_dot, shear, and PMX palm-side sign so back-to-back
            #        X-cross poses never flip), computes exact pure-translation tilt clearance across wrist/palm/knuckle/
            #        extended fingertips and smoothly closes wide TDA clap air gaps to skin-to-skin contact.
            #    (3) Filters the resulting per-hand IK correction delta through a single dt-scaled rate-limited EMA
            #        (zero stage-fighting, zero 1-frame teleports, zero finger deformation!).
            if len(arm_chains) == 2:
                _tl, _jpl, ua_l, fa_l, ha_l, ploc_l, _pw_l, _pf2_l = arm_chains[0]
                _tr, _jpr, ua_r, fa_r, ha_r, ploc_r, _pw_r, _pf2_r = arm_chains[1]
                h_wrist_p, h_palm_p, h_knuck_p, h_finger_r, _h_dorsal = self_hand_thick
                target_palm_sep = 2.0 * h_palm_p * 0.98
                target_wrist_sep = 2.0 * h_wrist_p * 0.94
                target_knuck_sep = 2.0 * h_knuck_p * 0.94
                target_finger_sep = 2.0 * h_finger_r * 0.96

                # Gentle clavicle protraction assist (<=8deg) when short arms (Loli) need extra reach to clap!
                def _assist_clavicle(tag_a, ua_a, tgt_ha_a, w_a):
                    clav = arm_clavicles.get(tag_a)
                    if clav is None:
                        return
                    reach_a = arm_reach_len.get(tag_a, 0.40)
                    d_sh = (tgt_ha_a - wpos[ua_a]).length
                    if d_sh <= reach_a * 0.92:
                        return
                    v_cur = wpos[ua_a] - wpos[clav]
                    v_des = tgt_ha_a - wpos[clav]
                    if v_cur.length_squared < 1e-8 or v_des.length_squared < 1e-8:
                        return
                    dq_full = v_cur.normalized().rotation_difference(v_des.normalized())
                    ang_c = dq_full.angle
                    if ang_c < 1e-5:
                        return
                    w_need = _smoothstep(reach_a * 0.92, reach_a * 1.04, d_sh) * w_a
                    max_c = math.radians(8.0)
                    step_c = min(max_c, ang_c * 0.55) * w_need
                    if step_c <= 1e-5:
                        return
                    dq_c = Quaternion(dq_full.axis, step_c)
                    q_cl_new = (dq_c @ wrot[clav]).normalized()
                    par_cl = parents[clav]
                    par_cl_q = wrot[par_cl] if par_cl else identity
                    pose[clav] = (pose[clav][0], ((par_cl_q @ local_rest[clav]).inverted() @ q_cl_new).normalized())
                    wrot[clav] = q_cl_new
                    wpos[ua_a] = wpos[clav] + (q_cl_new @ offset[ua_a])
                    wrot[ua_a] = (q_cl_new @ local_rest[ua_a] @ pose[ua_a][1]).normalized()
                    fa_cur = fa_l if tag_a == _tl else fa_r
                    ha_cur = ha_l if tag_a == _tl else ha_r
                    wpos[fa_cur] = wpos[ua_a] + (wrot[ua_a] @ offset[fa_cur])
                    wrot[fa_cur] = (wrot[ua_a] @ local_rest[fa_cur] @ pose[fa_cur][1]).normalized()
                    wpos[ha_cur] = wpos[fa_cur] + (wrot[fa_cur] @ offset[ha_cur])
                    wrot[ha_cur] = (wrot[fa_cur] @ local_rest[ha_cur] @ pose[ha_cur][1]).normalized()

                def _eval_hand_fk(tag_h: str, ha_b) -> dict[str, Vector]:
                    h_pos = {ha_b: wpos[ha_b]}
                    h_rot = {ha_b: wrot[ha_b]}
                    for fb, p_fb, lr_fb, off_fb in arm_finger_fk_specs.get(tag_h, ()):
                        if p_fb in h_pos:
                            pq = h_rot[p_fb]
                            h_pos[fb] = h_pos[p_fb] + pq @ off_fb
                            loc_q = pose[fb][1] if fb in pose else identity
                            h_rot[fb] = (pq @ lr_fb @ loc_q).normalized()
                    return {k: h_pos[b] for k, b in arm_finger_bones.get(tag_h, {}).items() if b in h_pos}

                raw_5b_l = zero.copy()
                raw_5b_r = zero.copy()
                if clap_dv_pmx is not None and clap_min_d_pmx < 0.28 and lm_w_scale > 1e-4:
                    w_clasp = _smoothstep(0.28, 0.08, clap_min_d_pmx) * lm_w_scale
                    if w_clasp > 1e-4:
                        d_f2_pmx = clap_f2_dv_pmx.length
                        d_w_pmx = clap_w_dv_pmx.length
                        # Smooth C1 anchor blend across palm, knuckle (f2), and wrist (zero discrete switch pops!)
                        w_f2 = _smoothstep(0.004, 0.028, clap_d_pmx - d_f2_pmx) * _smoothstep(-0.010, 0.016, d_w_pmx - d_f2_pmx)
                        w_wr = _smoothstep(0.006, 0.032, clap_d_pmx - d_w_pmx) * _smoothstep(-0.010, 0.016, d_f2_pmx - d_w_pmx)
                        w_sum_a = w_f2 + w_wr
                        if w_sum_a > 1.0:
                            w_f2 /= w_sum_a
                            w_wr /= w_sum_a
                            w_pm = 0.0
                        else:
                            w_pm = 1.0 - w_sum_a

                        anchor_l_loc = ploc_l * w_pm + arm_f2_loc.get(_tl, ploc_l) * w_f2
                        anchor_r_loc = ploc_r * w_pm + arm_f2_loc.get(_tr, ploc_r) * w_f2
                        raw_dv = clap_dv_pmx * w_pm + clap_f2_dv_pmx * w_f2 + clap_w_dv_pmx * w_wr
                        min_anchor_sep = target_palm_sep * w_pm + target_knuck_sep * w_f2 + target_wrist_sep * w_wr

                        po_l0 = wrot[ha_l] @ anchor_l_loc
                        po_r0 = wrot[ha_r] @ anchor_r_loc
                        ef_pl0 = wpos[ha_l] + po_l0
                        ef_pr0 = wpos[ha_r] + po_r0
                        cur_diff0 = ef_pl0 - ef_pr0

                        raw_d = raw_dv.length
                        if raw_d > 0.006:
                            dir_dv = raw_dv / raw_d
                        elif raw_d > 1e-4 and cur_diff0.length > 1e-4:
                            w_rd = _smoothstep(0.0001, 0.006, raw_d)
                            dir_dv = (cur_diff0.normalized() * (1.0 - w_rd) + (raw_dv / raw_d) * w_rd).normalized()
                        else:
                            dir_dv = cur_diff0.normalized() if cur_diff0.length > 1e-5 else Vector((1.0, 0.0, 0.0))
                        dv_des = dir_dv * max(min_anchor_sep, raw_d)

                        # Facing-palm 合掌 clearance & clap closure (pure translation along palm normal,
                        # NEVER mutating wrist rotation or fingers; continuously gated by PMX palm-side sign!)
                        if _tl in arm_palm_norm_loc and _tr in arm_palm_norm_loc:
                            n_l_w = (wrot[ha_l] @ arm_palm_norm_loc[_tl]).normalized()
                            n_r_w = (wrot[ha_r] @ arm_palm_norm_loc[_tr]).normalized()
                            face_dot = n_l_w.dot(n_r_w)
                            n_axis = n_l_w - n_r_w
                            if face_dot < -0.50 and n_axis.length_squared > 1e-6:
                                n_axis.normalize()  # points from Left palm toward Right palm
                                pmx_s_palm = (-clap_dv_pmx).dot(n_axis)
                                w_pmx_palm_side = _smoothstep(-0.020, 0.008, pmx_s_palm)
                                if w_pmx_palm_side > 1e-4:
                                    signed_sep = (-dv_des).dot(n_axis)
                                    tang_vec = dv_des + n_axis * signed_sep
                                    shear_t = tang_vec.length
                                    bs_clap = max(0.85, factor / 0.07306)
                                    w_face_ap = _smoothstep(-0.50, -0.78, face_dot)
                                    w_shear_ap = _smoothstep(0.085 * bs_clap, 0.030 * bs_clap, shear_t)
                                    w_ap = w_face_ap * w_shear_ap * w_pmx_palm_side

                                    # Pure-translation tilt clearance for tilted 合掌 wrists & extended fingertips
                                    tilt_pad = 0.0
                                    w_palm_like = (
                                        w_pm * _smoothstep(-0.60, -0.84, face_dot)
                                        * _smoothstep(0.055 * bs_clap, 0.022 * bs_clap, shear_t)
                                        * w_pmx_palm_side
                                    )
                                    if w_palm_like > 1e-4:
                                        p_off_l = wrot[ha_l] @ ploc_l
                                        p_off_r = wrot[ha_r] @ ploc_r
                                        d_wr_rel = (p_off_l - p_off_r).dot(n_axis)
                                        f2_off_l = wrot[ha_l] @ arm_f2_loc.get(_tl, ploc_l)
                                        f2_off_r = wrot[ha_r] @ arm_f2_loc.get(_tr, ploc_r)
                                        d_f2_rel = ((f2_off_r - p_off_r) - (f2_off_l - p_off_l)).dot(n_axis)
                                        extra_wr = max(0.0, (target_wrist_sep - d_wr_rel) - target_palm_sep)
                                        extra_f2 = max(0.0, (target_knuck_sep - d_f2_rel) - target_palm_sep)
                                        extra_tip = 0.0
                                        fpos_l = _eval_hand_fk(_tl, ha_l)
                                        fpos_r = _eval_hand_fk(_tr, ha_r)
                                        fwd_l_w = (wrot[ha_l] @ arm_hand_basis_loc[_tl][0]).normalized() if _tl in arm_hand_basis_loc else None
                                        fwd_r_w = (wrot[ha_r] @ arm_hand_basis_loc[_tr][0]).normalized() if _tr in arm_hand_basis_loc else None
                                        p_cur_l = wpos[ha_l] + p_off_l
                                        p_cur_r = wpos[ha_r] + p_off_r
                                        for _fk_b, _fk_p, _fk_t in (('Finger2', 'Finger21', 'Finger22'), ('Finger1', 'Finger11', 'Finger12')):
                                            if _fk_b in fpos_l and _fk_t in fpos_l and _fk_b in fpos_r and _fk_t in fpos_r:
                                                vl = fpos_l[_fk_t] - fpos_l[_fk_b]
                                                vr = fpos_r[_fk_t] - fpos_r[_fk_b]
                                                if vl.length_squared > 1e-8 and vr.length_squared > 1e-8:
                                                    w_ext = 1.0
                                                    if fwd_l_w is not None and fwd_r_w is not None:
                                                        w_ext = (
                                                            _smoothstep(0.25, 0.70, vl.normalized().dot(fwd_l_w))
                                                            * _smoothstep(0.25, 0.70, vr.normalized().dot(fwd_r_w))
                                                        )
                                                    if w_ext > 1e-4:
                                                        tl_p = fpos_l[_fk_t]
                                                        tr_p = fpos_r[_fk_t]
                                                        if _fk_p in fpos_l and (tl_p - fpos_l[_fk_p]).length_squared > 1e-8:
                                                            tl_p = tl_p + (tl_p - fpos_l[_fk_p]).normalized() * 0.014
                                                        if _fk_p in fpos_r and (tr_p - fpos_r[_fk_p]).length_squared > 1e-8:
                                                            tr_p = tr_p + (tr_p - fpos_r[_fk_p]).normalized() * 0.014
                                                        d_tip_rel = ((tr_p - p_cur_r) - (tl_p - p_cur_l)).dot(n_axis)
                                                        extra_tip = max(extra_tip, max(0.0, (target_finger_sep - d_tip_rel) - target_palm_sep) * w_ext)
                                        tilt_pad = min(0.016, max(extra_wr, extra_f2, extra_tip)) * w_palm_like

                                    safe_sep = min_anchor_sep + tilt_pad
                                    if signed_sep < safe_sep and w_ap > 1e-4:
                                        sep_new = signed_sep + (safe_sep - signed_sep) * w_ap
                                        dv_des = tang_vec - n_axis * sep_new
                                    elif (w_pm > 0.01 and comp.close_facing_claps
                                          and face_dot < -0.68 and safe_sep < signed_sep < 0.095 * bs_clap):
                                        w_face_cl = _smoothstep(-0.68, -0.88, face_dot)
                                        w_gap_zone = _smoothstep(0.095 * bs_clap, 0.068 * bs_clap, signed_sep)
                                        w_close = (
                                            w_pm * w_face_cl * w_gap_zone
                                            * _smoothstep(0.048 * bs_clap, 0.022 * bs_clap, shear_t)
                                            * w_pmx_palm_side
                                        )
                                        if w_close > 1e-4:
                                            sep_new = signed_sep + (safe_sep - signed_sep) * w_close
                                            dv_des = tang_vec - n_axis * sep_new

                        # Single smooth 1x1 palm-slab clearance ([Hand_L, Finger2_L] vs [Hand_R, Finger2_R])
                        # applied directly to dv_des BEFORE the rate-limited EMA: prevents wrist-through-palm
                        # slicing (e.g. Kamippoina f3003/f5596/f5636) with ZERO finger/thumb/wrist mutation
                        # and ZERO multi-stage oscillation!
                        mid0 = (ef_pl0 + ef_pr0) * 0.5
                        tgt_l0 = (mid0 + dv_des * 0.5) - po_l0
                        tgt_r0 = (mid0 - dv_des * 0.5) - po_r0
                        f2_wl = wrot[ha_l] @ arm_f2_loc.get(_tl, ploc_l)
                        f2_wr = wrot[ha_r] @ arm_f2_loc.get(_tr, ploc_r)
                        # Asymmetric core centerline slightly toward palmar/dorsal average
                        r_slab = 0.5 * (h_palm_p + _h_dorsal) * 0.90
                        r_slab2 = 2.0 * r_slab
                        dx_s, dy_s, dz_s, d2_s = _seg_seg_closest(
                            tgt_l0, tgt_l0 + f2_wl, tgt_r0, tgt_r0 + f2_wr
                        )
                        if d2_s < r_slab2 * r_slab2:
                            d_s = math.sqrt(d2_s)
                            pen_s = r_slab2 - d_s
                            if d_s > 1e-4:
                                u_s = Vector((dx_s / d_s, dy_s / d_s, dz_s / d_s))
                            else:
                                u_s = dir_dv.copy()
                            # Smooth hemisphere bias if palms are roughly facing (never flipping deep back-to-back!)
                            if _tl in arm_palm_norm_loc and _tr in arm_palm_norm_loc:
                                _nl_s = (wrot[ha_l] @ arm_palm_norm_loc[_tl]).normalized()
                                _nr_s = (wrot[ha_r] @ arm_palm_norm_loc[_tr]).normalized()
                                _fd_s = _nl_s.dot(_nr_s)
                                _na_s = _nl_s - _nr_s
                                if _fd_s < -0.45 and _na_s.length_squared > 1e-6:
                                    _na_s.normalize()
                                    _pmx_sp_s = (-clap_dv_pmx).dot(_na_s)
                                    _w_f_s = _smoothstep(-0.45, -0.72, _fd_s)
                                    if _pmx_sp_s > -0.028:
                                        _pref_s = -_na_s
                                        _w_side = _smoothstep(-0.028, 0.005, _pmx_sp_s) * _w_f_s
                                    else:
                                        _pref_s = _na_s
                                        _w_side = _smoothstep(-0.028, -0.048, _pmx_sp_s) * _w_f_s
                                    if _w_side > 1e-4 and u_s.dot(_pref_s) < 0.40:
                                        _w_bl = _w_side * _smoothstep(0.40, -0.20, u_s.dot(_pref_s))
                                        _cand_u = u_s * (1.0 - _w_bl) + _pref_s * _w_bl
                                        if _cand_u.length_squared > 1e-6:
                                            u_s = _cand_u.normalized()
                            push_s = u_s * min(0.055, pen_s)
                            tgt_l0 = tgt_l0 + push_s * 0.5
                            tgt_r0 = tgt_r0 - push_s * 0.5

                        raw_5b_l = (tgt_l0 - wpos[ha_l]) * w_clasp
                        raw_5b_r = (tgt_r0 - wpos[ha_r]) * w_clasp
                        if raw_5b_l.length > 0.14:
                            raw_5b_l = raw_5b_l.normalized() * 0.14
                        if raw_5b_r.length > 0.14:
                            raw_5b_r = raw_5b_r.normalized() * 0.14

                # Single smooth dt-scaled rate-limited EMA on the Pass 5b delta (zero 1-frame jitter spikes!)
                alpha_5b = 1.0 - (1.0 - 0.55) ** dt_30
                max_5b_step = 0.018 * dt_30
                sm_5b = {}
                for _t5b, _raw_d5b in ((_tl, raw_5b_l), (_tr, raw_5b_r)):
                    if _t5b in prev_5b_delta:
                        p5b = prev_5b_delta[_t5b]
                        cand_5b = p5b.lerp(_raw_d5b, alpha_5b)
                        diff_5b = cand_5b - p5b
                        if diff_5b.length > max_5b_step:
                            cand_5b = p5b + diff_5b.normalized() * max_5b_step
                        sm_d = cand_5b
                    else:
                        sm_d = _raw_d5b
                    if sm_d.length_squared < 1e-8:
                        sm_d = zero.copy()
                    prev_5b_delta[_t5b] = sm_d
                    sm_5b[_t5b] = sm_d

                if sm_5b[_tl].length > 0.0005 or sm_5b[_tr].length > 0.0005:
                    tgt_l_f = wpos[ha_l] + sm_5b[_tl]
                    tgt_r_f = wpos[ha_r] + sm_5b[_tr]
                    w_l_ik = _smoothstep(0.0005, 0.006, sm_5b[_tl].length)
                    w_r_ik = _smoothstep(0.0005, 0.006, sm_5b[_tr].length)
                    if w_l_ik > 1e-4:
                        _assist_clavicle(_tl, ua_l, tgt_l_f, w_l_ik)
                    if w_r_ik > 1e-4:
                        _assist_clavicle(_tr, ua_r, tgt_r_f, w_r_ik)
                    if w_l_ik > 1e-4:
                        _apply_arm_ik(_tl, ua_l, fa_l, ha_l, tgt_l_f, w_l_ik)
                    if w_r_ik > 1e-4:
                        _apply_arm_ik(_tr, ua_r, fa_r, ha_r, tgt_r_f, w_r_ik)

            # Pass 5p: Stationary-Pole Hand Grip IK + Anatomical-Hinge Swivel Anti-Penetration!
            #    (1) Locks gripping palms smoothly onto the fixed cylinder surface (eliminating both clipping
            #        AND cross-profile air gaps across Loli/Girl/Lady).
            #    (2) Clears hand-chord [Hand, Finger2] & wrist outside the pole on ALL frames.
            #    (3) Uses closed-form elbow swivel strictly inside the anatomically legal ±94deg shoulder-twist
            #        cone around zero-twist forward flexion, searching for optimal forearm/upperarm pole clearance
            #        and aligning UpperArm's hinge directly so Stage 5d preserves wrist placement to <1mm!
            if pole_cfg is not None:
                r_chord_min = pole_r + 0.0138
                r_wrist_min = pole_r + 0.0178
                max_phi_rad = math.radians(94.0)
                max_phi_step = math.radians(10.0) * dt_30
                for tag, side_jp, ua, fa, ha, _palm_loc, pmx_wrist, pmx_f2 in arm_chains:
                    if ua not in wpos or fa not in wpos or ha not in wpos:
                        continue
                    g_info = pole_grip_info.get(tag)
                    if g_info is None:
                        g_info = _eval_src_pole_grip(pmx_pose, side_jp, pmx_wrist, pmx_f2)
                    w_grip, u_xy, r_pt = g_info
                    v_hf = wrot[ha] @ arm_f2_loc[tag]
                    cur_w = wpos[ha].copy()
                    cur_palm = cur_w + v_hf * 0.65

                    # 1) Grip lock onto pole surface preserving natural Endfield vertical height
                    if w_grip > 1e-4:
                        des_palm = Vector((pole_x + u_xy.x * r_pt, pole_y + u_xy.y * r_pt, cur_palm.z))
                        des_w = des_palm - v_hf * 0.65
                        w_cand = cur_w.lerp(des_w, w_grip)
                    else:
                        w_cand = cur_w.copy()

                    # 2) Exact 2D hand-chord [Hand, Finger2] & wrist clearance outside pole cylinder
                    in_pole_z = (pole_z_min - 0.06 <= w_cand.z <= pole_z_max + 0.08)
                    if in_pole_z:
                        sh_xy = Vector((wpos[ua].x - pole_x, wpos[ua].y - pole_y))
                        fb_u = u_xy if w_grip > 0.10 else (sh_xy.normalized() if sh_xy.length > 1e-4 else Vector((1.0, 0.0)))
                        for _pass_c in range(2):
                            cx, cy, d_seg, _ts = _seg2d_closest(
                                w_cand.x, w_cand.y, w_cand.x + v_hf.x, w_cand.y + v_hf.y, pole_x, pole_y)
                            if d_seg < r_chord_min:
                                if d_seg > 0.008:
                                    uo = Vector((cx / d_seg, cy / d_seg))
                                    if w_grip > 0.25 and uo.dot(u_xy) < 0.0:
                                        uo = u_xy
                                        push = r_chord_min + d_seg
                                    else:
                                        push = r_chord_min - d_seg
                                else:
                                    uo = fb_u
                                    push = r_chord_min + 0.004
                                w_cand.x += uo.x * push
                                w_cand.y += uo.y * push
                            wx_p, wy_p = w_cand.x - pole_x, w_cand.y - pole_y
                            d_w = math.hypot(wx_p, wy_p)
                            if d_w < r_wrist_min:
                                if d_w > 0.008:
                                    uw = Vector((wx_p / d_w, wy_p / d_w))
                                    if w_grip > 0.25 and uw.dot(u_xy) < 0.0:
                                        uw = u_xy
                                        push_w = r_wrist_min + d_w
                                    else:
                                        push_w = r_wrist_min - d_w
                                else:
                                    uw = fb_u
                                    push_w = r_wrist_min + 0.004
                                w_cand.x += uw.x * push_w
                                w_cand.y += uw.y * push_w

                    # 3) Vertical pole reach slide: if 3D dist slightly exceeds arm reach while gripping,
                    #    slide ONLY w_cand.z along the vertical cylinder so XY stays 100% locked to the pole!
                    l1 = (wpos[fa] - wpos[ua]).length
                    l2 = (wpos[ha] - wpos[fa]).length
                    reach_tot = l1 + l2
                    r_reach = reach_tot * 0.968
                    if w_grip > 0.15 and reach_tot > 1e-4:
                        d_xy_sh = math.hypot(w_cand.x - wpos[ua].x, w_cand.y - wpos[ua].y)
                        d_3d_sh = (w_cand - wpos[ua]).length
                        if d_3d_sh > r_reach and d_xy_sh < r_reach - 0.005:
                            max_dz = math.sqrt(max(0.0, r_reach * r_reach - d_xy_sh * d_xy_sh))
                            dz_cur = w_cand.z - wpos[ua].z
                            w_cand.z = wpos[ua].z + math.copysign(max_dz, dz_cur)

                    # Check whether arm needs pole grip OR hand/forearm/upperarm pole clearance
                    r_fa_rad = self_ef_radii.get(f'{tag.lower()}_forearm', (0.025,))[0]
                    r_ua_rad = self_ef_radii.get(f'{tag.lower()}_uparm', (0.032,))[0]
                    pre_arm_pen = 0.0
                    if in_pole_z:
                        _, _, d_fa0, t_fa0 = _seg2d_closest(wpos[fa].x, wpos[fa].y, w_cand.x, w_cand.y, pole_x, pole_y)
                        if t_fa0 <= 0.85:
                            tc0 = min(0.82, t_fa0)
                            r_req0 = (pole_r + r_fa_rad + 0.005) * (1.0 - tc0) + r_wrist_min * tc0
                            pre_arm_pen = max(pre_arm_pen, r_req0 - d_fa0)
                        _, _, d_ua0, t_ua0 = _seg2d_closest(wpos[ua].x, wpos[ua].y, wpos[fa].x, wpos[fa].y, pole_x, pole_y)
                        if t_ua0 >= 0.15:
                            pre_arm_pen = max(pre_arm_pen, (pole_r + r_ua_rad + 0.004) - d_ua0)

                    move_d = (w_cand - cur_w).length
                    w_pole_raw = max(
                        w_grip,
                        _smoothstep(0.0002, 0.004, move_d),
                        _smoothstep(0.0005, 0.008, pre_arm_pen),
                    )
                    # Instant engagement on grip/collision (zero pole clipping!), smooth 4-5 frame elbow swivel
                    # unwind on release (prevents 15-25cm 1-frame elbow snap when releasing pole while hand
                    # follows FK immediately via w_cand!).
                    prev_pw = prev_pole_w.get(tag, 0.0)
                    w_pole_ik = max(w_pole_raw, prev_pw - 0.22 * dt_30)
                    if w_pole_ik <= 1e-4 or l1 < 1e-4 or l2 < 1e-4:
                        prev_pole_w.pop(tag, None)
                        prev_pole_phi.pop(tag, None)
                        continue
                    prev_pole_w[tag] = w_pole_ik

                    # 4) Closed-form Anatomical Swivel 2-Bone IK strictly inside [-94deg, +94deg] twist cone!
                    sh_p = wpos[ua]
                    to_tgt = w_cand - sh_p
                    d_sh = to_tgt.length
                    if d_sh < 1e-5:
                        continue
                    u_dir = to_tgt / d_sh
                    min_d = abs(l1 - l2) + min(l1, l2) * 1e-4
                    max_d = reach_tot - min(l1, l2) * 1e-4
                    d_c = max(min_d, min(max_d, d_sh))
                    a_ik = (l1 * l1 - l2 * l2 + d_c * d_c) / (2.0 * d_c)
                    h_ik = math.sqrt(max(0.0, l1 * l1 - a_ik * a_ik))

                    ax_ua, ax_fa, fwd_perp, hinge_fa, _ax_h_unused = arm_rest_axes[tag]

                    par_ua = parents[ua]
                    par_ua_q = wrot[par_ua] if par_ua else identity
                    ua_rest_now = (par_ua_q @ local_rest[ua]).normalized()
                    rest_ua_axis = (ua_rest_now @ ax_ua).normalized()
                    q_sw0 = (rest_ua_axis.rotation_difference(u_dir) @ ua_rest_now).normalized()
                    fwd_0 = (q_sw0 @ local_rest[fa]) @ fwd_perp
                    e0 = -(fwd_0 - u_dir * fwd_0.dot(u_dir))
                    if e0.length_squared < 1e-8:
                        e0 = (ua_rest_now @ Vector((0.0, 1.0, 0.0)))
                        e0 = e0 - u_dir * e0.dot(u_dir)
                    if e0.length_squared < 1e-8:
                        continue
                    e0.normalize()
                    e1 = u_dir.cross(e0).normalized()

                    # Natural FK swivel angle projected onto (e0, e1)
                    v_u_fk = wpos[fa] - sh_p
                    v_l_fk = wpos[ha] - wpos[fa]
                    fk_bend = math.degrees(math.acos(max(-1.0, min(1.0, v_u_fk.normalized().dot(v_l_fk.normalized())))))
                    p_fk = v_u_fk - u_dir * v_u_fk.dot(u_dir)
                    if p_fk.length_squared > 1e-6 and fk_bend >= 10.0:
                        p_fk.normalize()
                        phi_fk_raw = math.atan2(p_fk.dot(e1), p_fk.dot(e0))
                    elif tag in prev_pole_phi:
                        phi_fk_raw = prev_pole_phi[tag]
                    else:
                        phi_fk_raw = 0.0

                    # Seed swivel preference from Stage 5d's continuous UpperArm roll on grip entry so
                    # grabbing the pole NEVER flips elbow sides across 0deg and never fights Stage 5d!
                    seed_phi = prev_pole_phi.get(tag)
                    if seed_phi is None and tag in prev_5d_uatw_out:
                        seed_phi = max(-max_phi_rad, min(max_phi_rad, prev_5d_uatw_out[tag]))
                    if abs(phi_fk_raw) > math.radians(115.0):
                        if seed_phi is not None:
                            phi_pref = max(-max_phi_rad, min(max_phi_rad, seed_phi))
                        else:
                            phi_pref = math.copysign(max_phi_rad * 0.75, phi_fk_raw)
                    else:
                        phi_pref = max(-max_phi_rad, min(max_phi_rad, phi_fk_raw))

                    def _arm_pole_cost(phi_val: float, w_tgt_pos: Vector):
                        pl_v = e0 * math.cos(phi_val) + e1 * math.sin(phi_val)
                        el_p = sh_p + u_dir * a_ik + pl_v * h_ik
                        pen_val = 0.0
                        if in_pole_z:
                            _, _, d_f, t_f = _seg2d_closest(el_p.x, el_p.y, w_tgt_pos.x, w_tgt_pos.y, pole_x, pole_y)
                            if t_f <= 0.85:
                                tc = min(0.82, t_f)
                                r_req = (pole_r + r_fa_rad + 0.005) * (1.0 - tc) + r_wrist_min * tc
                                if d_f < r_req:
                                    pen_val = max(pen_val, r_req - d_f)
                            _, _, d_u, t_u = _seg2d_closest(sh_p.x, sh_p.y, el_p.x, el_p.y, pole_x, pole_y)
                            if t_u >= 0.15:
                                r_ureq = pole_r + r_ua_rad + 0.004
                                if d_u < r_ureq:
                                    pen_val = max(pen_val, r_ureq - d_u)
                        return pen_val, el_p

                    pen_pref, _ = _arm_pole_cost(phi_pref, w_cand)
                    phi_best = phi_pref
                    if pen_pref > 1e-4:
                        # Fine 37-point search + local continuous refinement in [-94deg, +94deg] (eliminates grid-hopping!)
                        prev_p_ref = prev_pole_phi.get(tag, phi_pref)
                        best_score = pen_pref * 100.0
                        for si in range(-18, 19):
                            cand_phi = max_phi_rad * (si / 18.0)
                            pen_c, _ = _arm_pole_cost(cand_phi, w_cand)
                            dev = abs(cand_phi - phi_pref) * 0.35 + abs(cand_phi - prev_p_ref) * 0.30
                            score = pen_c * 100.0 + dev
                            if score < best_score:
                                best_score = score
                                phi_best = cand_phi
                        # Local continuous refinement around phi_best (±5deg in 0.8deg steps)
                        step_loc = max_phi_rad / 18.0
                        center_phi = phi_best
                        for k_loc in range(-6, 7):
                            cand_phi = max(-max_phi_rad, min(max_phi_rad, center_phi + step_loc * (k_loc / 6.0)))
                            pen_c, _ = _arm_pole_cost(cand_phi, w_cand)
                            dev = abs(cand_phi - phi_pref) * 0.35 + abs(cand_phi - prev_p_ref) * 0.30
                            score = pen_c * 100.0 + dev
                            if score < best_score:
                                best_score = score
                                phi_best = cand_phi

                    # Smooth EMA + rate-limit on elbow swivel phi (zero chitter, resets on scene cuts!)
                    if tag in prev_pole_phi:
                        prev_p = prev_pole_phi[tag]
                        d_phi = max(-max_phi_step, min(max_phi_step, (phi_best - prev_p) * 0.55))
                        phi_use = max(-max_phi_rad, min(max_phi_rad, prev_p + d_phi))
                    else:
                        phi_use = phi_best
                    prev_pole_phi[tag] = phi_use

                    # Fallback radial nudge ONLY if arm is so straight that no legal swivel clears the pole
                    pen_final, el_pos = _arm_pole_cost(phi_use, w_cand)
                    if in_pole_z and pen_final > 0.008:
                        fx2, fy2, d_fa2, t_fa2 = _seg2d_closest(el_pos.x, el_pos.y, w_cand.x, w_cand.y, pole_x, pole_y)
                        if t_fa2 <= 0.82 and d_fa2 < pole_r + 0.020:
                            sh_xy = Vector((sh_p.x - pole_x, sh_p.y - pole_y))
                            sh_u = sh_xy.normalized() if sh_xy.length > 1e-4 else Vector((1.0, 0.0))
                            n2 = Vector((fx2 / d_fa2, fy2 / d_fa2)) if d_fa2 > 0.008 else sh_u
                            if n2.dot(sh_u) < -0.15:
                                n2 = sh_u
                            nudge = min(0.028, (pole_r + 0.022) - d_fa2)
                            w_cand = w_cand + Vector((n2.x * nudge, n2.y * nudge, 0.0))
                            to_tgt = w_cand - sh_p
                            d_sh = to_tgt.length
                            if d_sh > 1e-5:
                                u_dir = to_tgt / d_sh
                                d_c = max(min_d, min(max_d, d_sh))
                                a_ik = (l1 * l1 - l2 * l2 + d_c * d_c) / (2.0 * d_c)
                                h_ik = math.sqrt(max(0.0, l1 * l1 - a_ik * a_ik))
                                q_sw0 = (rest_ua_axis.rotation_difference(u_dir) @ ua_rest_now).normalized()
                                fwd_0 = (q_sw0 @ local_rest[fa]) @ fwd_perp
                                e0 = -(fwd_0 - u_dir * fwd_0.dot(u_dir))
                                if e0.length_squared > 1e-8:
                                    e0.normalize()
                                    e1 = u_dir.cross(e0).normalized()
                                pl_v = e0 * math.cos(phi_use) + e1 * math.sin(phi_use)
                                el_pos = sh_p + u_dir * a_ik + pl_v * h_ik

                    # Construct exact anatomical-hinge-aligned UpperArm & Forearm world rotations!
                    new_u = (el_pos - sh_p).normalized()
                    new_l = (w_cand - el_pos).normalized()
                    q_ua_sw = (rest_ua_axis.rotation_difference(new_u) @ ua_rest_now).normalized()
                    q_fa_r0 = (q_ua_sw @ local_rest[fa]).normalized()
                    cur_h = q_fa_r0 @ hinge_fa
                    cur_h_p = cur_h - new_u * cur_h.dot(new_u)
                    des_h = new_u.cross(new_l)
                    if cur_h_p.length_squared > 1e-8 and des_h.length_squared > 1e-8:
                        cur_h_p.normalize()
                        des_h.normalize()
                        c_a = max(-1.0, min(1.0, cur_h_p.dot(des_h)))
                        s_a = new_u.dot(cur_h_p.cross(des_h))
                        roll_a = math.atan2(s_a, c_a)
                        q_ua_ik = (Quaternion(new_u, roll_a) @ q_ua_sw).normalized()
                    else:
                        q_ua_ik = q_ua_sw

                    q_fa_r1 = (q_ua_ik @ local_rest[fa]).normalized()
                    rest_fa_dir = (q_fa_r1 @ ax_fa).normalized()
                    hinge_w1 = (q_fa_r1 @ hinge_fa).normalized()
                    flex_a = math.atan2(
                        hinge_w1.dot(rest_fa_dir.cross(new_l)),
                        max(-1.0, min(1.0, rest_fa_dir.dot(new_l))),
                    )
                    flex_a = max(0.0, min(math.radians(150.0), flex_a))
                    q_fa_ik = (q_fa_r1 @ Quaternion(hinge_fa, flex_a)).normalized()

                    # Align q0_cur axially to its own anatomical elbow hinge BEFORE slerping during partial pole
                    # transitions (0 < w_bl < 1) so UpperArm never twists 50-90deg entering/leaving a pole grip!
                    q0_cur = wrot[ua]
                    q1_cur = wrot[fa]
                    w_bl = min(1.0, max(0.0, w_pole_ik))
                    if 1e-4 < w_bl < 0.999 and v_u_fk.length_squared > 1e-8 and v_l_fk.length_squared > 1e-8:
                        u_fk_a = v_u_fk.normalized()
                        u_fk_b = v_l_fk.normalized()
                        h_fk_now = (q0_cur @ local_rest[fa]) @ hinge_fa
                        h_fk_p = h_fk_now - u_fk_a * h_fk_now.dot(u_fk_a)
                        des_fk_h = u_fk_a.cross(u_fk_b)
                        if h_fk_p.length_squared > 1e-8 and des_fk_h.length_squared > 1e-8 and fk_bend > 6.0:
                            h_fk_p.normalize()
                            des_fk_h.normalize()
                            r_fk = math.atan2(u_fk_a.dot(h_fk_p.cross(des_fk_h)), max(-1.0, min(1.0, h_fk_p.dot(des_fk_h))))
                            q0_test = (Quaternion(u_fk_a, r_fk) @ q0_cur).normalized()
                            tw_fk_t = _axial_twist_angle((ua_rest_now.inverted() @ q0_test).normalized(), ax_ua, prev_5d_uatw_out.get(tag))
                            if abs(tw_fk_t) <= math.radians(118.0):
                                q0_cur = q0_test
                    if q0_cur.dot(q_ua_ik) < 0.0:
                        q_ua_ik = -q_ua_ik
                    if q1_cur.dot(q_fa_ik) < 0.0:
                        q_fa_ik = -q_fa_ik
                    q_ua_out = q0_cur.slerp(q_ua_ik, w_bl).normalized()
                    q_fa_out = q1_cur.slerp(q_fa_ik, w_bl).normalized()

                    pose[ua] = (zero, (ua_rest_now.inverted() @ q_ua_out).normalized())
                    pose[fa] = (zero, ((q_ua_out @ local_rest[fa]).inverted() @ q_fa_out).normalized())
                    pose[ha] = (zero, ((q_fa_out @ local_rest[ha]).inverted() @ wrot[ha]).normalized())
                    wrot[ua] = q_ua_out
                    wrot[fa] = q_fa_out
                    wpos[fa] = wpos[ua] + q_ua_out @ offset[fa]
                    wpos[ha] = wpos[fa] + q_fa_out @ offset[ha]

        # Update stable per-arm elbow pole memory after Stage 5 Contact IK (used on next frame if arm crosses straight!)
        for tag, _side_jp, ua, fa, ha, _pl, _pw, _pf2 in arm_chains:
            if ua in wpos and fa in wpos and ha in wpos:
                vu_m = wpos[fa] - wpos[ua]
                vl_m = wpos[ha] - wpos[fa]
                vc_m = wpos[ha] - wpos[ua]
                if vu_m.length > 1e-4 and vl_m.length > 1e-4 and vc_m.length > 1e-4:
                    b_deg = math.degrees(math.acos(max(-1.0, min(1.0, vu_m.normalized().dot(vl_m.normalized())))))
                    if b_deg >= 12.0:
                        cd = vc_m.normalized()
                        pl_m = vu_m - cd * vu_m.dot(cd)
                        if pl_m.length_squared > 1e-6:
                            pl_m.normalize()
                            if tag in prev_arm_pole:
                                alpha_pl = 1.0 - (1.0 - 0.45) ** dt_30
                                prev_arm_pole[tag] = prev_arm_pole[tag].lerp(pl_m, alpha_pl).normalized()
                            else:
                                prev_arm_pole[tag] = pl_m
                    elif tag in arm_rest_axes and ua in wrot:
                        # Straight arm: continuously track UpperArm's own anatomical elbow-back direction
                        # `-(q_fa_rest_now @ fwd_perp)` so spins while straight NEVER leave an inverted
                        # world-space `prev_arm_pole` that flips the elbow 180deg on the next Contact IK frame!
                        _ax_ua, _ax_fa, _fwd_perp, _h_fa, _ax_h = arm_rest_axes[tag]
                        nat_pole = -((wrot[ua] @ local_rest[fa]).normalized() @ _fwd_perp)
                        cd = vc_m.normalized()
                        nat_perp = nat_pole - cd * nat_pole.dot(cd)
                        if nat_perp.length_squared > 1e-6:
                            nat_perp.normalize()
                            if tag in prev_arm_pole and prev_arm_pole[tag].dot(nat_perp) > -0.2:
                                alpha_pl = 1.0 - (1.0 - 0.45) ** dt_30
                                prev_arm_pole[tag] = prev_arm_pole[tag].lerp(nat_perp, alpha_pl).normalized()
                            else:
                                prev_arm_pole[tag] = nat_perp

        # 5d. Strict 1-DOF Anatomical Elbow Hinge Alignment + Shoulder Twist Guard + Soft Wrist Guard!
        #     Runs AFTER Stage 5 Contact IK:
        #     - Derives exact coordinate-free forward elbow hinge `(ax_fa x fwd_perp)` per rig & side
        #     - Aligns UpperArm axially with continuous unwrapping while blocking >118deg shoulder corkscrew
        #     - Enforces strict 1-DOF Forearm flexion in [0, 152deg] (ZERO backward hyperextension, ZERO valgus, ZERO twist!)
        if arm_chains:
            max_w_roll = math.radians(150.0)
            max_w_swing = math.radians(68.0)
            max_roll_step = math.radians(22.0)
            max_ua_twist = math.radians(118.0)
            max_el_flex = math.radians(152.0)
            for tag, side_jp, ua, fa, ha, _palm_loc, _pw, _pf2 in arm_chains:
                if ua not in wrot or fa not in wrot or ha not in wrot:
                    continue
                v_ua = wpos[fa] - wpos[ua]
                v_fa = wpos[ha] - wpos[fa]
                if v_ua.length_squared < 1e-8 or v_fa.length_squared < 1e-8:
                    continue
                u_ua = v_ua.normalized()
                u_fa = v_fa.normalized()
                bend_deg = math.degrees(math.acos(max(-1.0, min(1.0, u_ua.dot(u_fa)))))
                ax_ua, ax_fa, fwd_perp, hinge_fa, ax_h = arm_rest_axes[tag]

                par_ua = parents[ua]
                par_ua_q = wrot[par_ua] if par_ua else identity
                ua_rest_now = (par_ua_q @ local_rest[ua]).normalized()

                # (a) Rotate UpperArm axially around u_ua to align Forearm's anatomical hinge with (u_ua x u_fa)
                #     Tracks ABSOLUTE UpperArm axial twist (`prev_5d_uatw_out`) instead of a relative delta:
                #     - Holds steady axial roll across shallow bends (eliminating ±22deg/frame breathing ping-pong!)
                #     - Zero whiplash when Pass 5p pole-IK hands off back to FK on grip release!
                #     - Enforces smooth anatomical shoulder twist guard in [-118deg, +118deg] relative to Clavicle.
                q_fa_rest_now = (wrot[ua] @ local_rest[fa]).normalized()
                cur_hinge_w = q_fa_rest_now @ hinge_fa
                cur_hinge_perp = cur_hinge_w - u_ua * cur_hinge_w.dot(u_ua)
                cross_uf = u_ua.cross(u_fa)
                q_ua_cur_loc = (ua_rest_now.inverted() @ wrot[ua]).normalized()
                prev_out = prev_5d_uatw_out.get(tag)
                cur_ua_tw = _axial_twist_angle(q_ua_cur_loc, ax_ua, prev_out)
                # Preserve PMX `腕捩` (upper-arm twist) on straight/shallow arms so bicep roll lives on UpperArm/UpArmTwist
                # instead of spilling onto ForeTwist/Hand!
                pmx_wt_tw = 0.0
                pmx_wt_name = side_jp + '腕捩'
                pmx_arm_name = side_jp + '腕'
                if pmx_wt_name in pmx_pose and pmx_arm_name in pmx_pose:
                    dq_wt_w = (pmx_pose[pmx_wt_name][1] @ pmx_pose[pmx_arm_name][1].inverted()).normalized()
                    pmx_wt_tw = _axial_twist_angle(dq_wt_w, u_ua)
                clamped_cur_tw = max(-max_ua_twist, min(max_ua_twist, cur_ua_tw + pmx_wt_tw))

                if cur_hinge_perp.length_squared > 1e-8 and cross_uf.length > 1e-4 and bend_deg > 4.0:
                    cur_hinge_perp.normalize()
                    des_hinge_w = cross_uf.normalized()
                    w_align = _smoothstep(6.0, 22.0, bend_deg)
                    c_ang = max(-1.0, min(1.0, cur_hinge_perp.dot(des_hinge_w)))
                    s_ang = u_ua.dot(cur_hinge_perp.cross(des_hinge_w))
                    raw_roll = math.atan2(s_ang, c_ang)
                    cand_tw = cur_ua_tw + raw_roll
                    # Pick equivalent branch inside [-180, +180] if wrapping brings it closer to legal [-118, +118]
                    if cand_tw > math.pi and (cand_tw - 2.0 * math.pi) >= -max_ua_twist - 0.35:
                        cand_tw -= 2.0 * math.pi
                    elif cand_tw < -math.pi and (cand_tw + 2.0 * math.pi) <= max_ua_twist + 0.35:
                        cand_tw += 2.0 * math.pi
                    # Block shallow backward FK noise from yanking UpperArm toward ±118deg
                    w_shallow = _smoothstep(22.0, 38.0, bend_deg)
                    tw_excess = _smoothstep(math.radians(150.0), math.radians(118.0), abs(cand_tw))
                    w_legal = w_shallow + (1.0 - w_shallow) * tw_excess
                    aligned_tw = max(-max_ua_twist, min(max_ua_twist, cand_tw))
                    aligned_tw = clamped_cur_tw + (aligned_tw - clamped_cur_tw) * w_legal
                    target_tw = clamped_cur_tw + (aligned_tw - clamped_cur_tw) * w_align
                else:
                    # Straight arm: continuously track the real VMD FK UpperArm + 腕捩 roll (`clamped_cur_tw`)
                    # instead of freezing at stale `prev_out`, preventing 80-120deg backlog snaps when
                    # the elbow bends again after an extended arm sweep!
                    target_tw = clamped_cur_tw

                target_tw = max(-max_ua_twist, min(max_ua_twist, target_tw))
                if prev_out is not None:
                    # On active pole-grip frames, Pass 5p already rate-limited elbow swivel smoothly at 10deg/f;
                    # allow 48deg/f Clavicle-local twist headroom on pole grips and 36deg/f on fast dances!
                    is_pole_grip_arm = (pole_cfg is not None and pole_grip_info.get(tag, (0.0,))[0] > 0.25)
                    max_tw_step = math.radians(48.0 if is_pole_grip_arm else 36.0) * dt_30
                    tw_out = prev_out + max(-max_tw_step, min(max_tw_step, target_tw - prev_out))
                else:
                    tw_out = target_tw
                prev_5d_uatw_out[tag] = tw_out
                prev_5d_uatw[tag] = tw_out

                d_roll = tw_out - cur_ua_tw
                if abs(d_roll) > 1e-6:
                    q_ua_new = (Quaternion(u_ua, d_roll) @ wrot[ua]).normalized()
                    q_ua_loc = (ua_rest_now.inverted() @ q_ua_new).normalized()
                else:
                    q_ua_new = wrot[ua]
                    q_ua_loc = q_ua_cur_loc
                pose[ua] = (pose[ua][0], q_ua_loc)
                wrot[ua] = q_ua_new

                # (b) Twist-Free Anatomical Elbow Swing on Forearm (Singularity-Free & Zero Hand-Whip!):
                #     - When UpperArm aligned with `(u_ua x u_fa)` in (a), `rot_ax` lies directly in the
                #       anatomical forward flexion plane `(ax_fa, fwd_perp)`, so the twist-free swing
                #       `ax_fa.rotation_difference(rot_ax)` IS strict 1-DOF forward hinge flexion!
                #     - When UpperArm is transitioning through a shallow bend (`w_align < 1`), slewing, or
                #       clamped at `±118deg` shoulder twist, keeping twist-free swing preserves BOTH 0deg
                #       forearm axial twist (no elbow candy-wrapper collapse; pronation lives in Hand ->
                #       ForeTwist) AND exact smooth hand position (eliminating 70-103mm hinge-projection
                #       whips and `fwd_proj` sign-crossing collapses)!
                q_fa_rest_after = (wrot[ua] @ local_rest[fa]).normalized()
                q_fa_delta = (q_fa_rest_after.inverted() @ wrot[fa]).normalized()
                rot_ax = (q_fa_delta @ ax_fa).normalized()
                bend_true = math.acos(max(-1.0, min(1.0, rot_ax.dot(ax_fa))))
                flex_clamped = max(0.0, min(max_el_flex, bend_true))
                prev_5d_flex[tag] = flex_clamped
                if flex_clamped > 1e-5:
                    q_fa_clean = ax_fa.rotation_difference(rot_ax).normalized()
                    if bend_true > max_el_flex + 1e-5:
                        sw_ax = q_fa_clean.axis
                        q_fa_clean = Quaternion(sw_ax, flex_clamped).normalized()
                else:
                    q_fa_clean = identity
                q_fa_new = (q_fa_rest_after @ q_fa_clean).normalized()
                pose[fa] = (pose[fa][0], q_fa_clean)
                wrot[fa] = q_fa_new
                wpos[ha] = wpos[fa] + (q_fa_new @ offset[ha])

                # (c) Recompute Hand local delta to preserve wrot[Hand] 100% (forearm pronation/supination lives
                #     naturally in Hand axial roll and distributes 65% onto ForeTwist/ForeTwist1 in Step 6 —
                #     NEVER clamp Hand roll to ±105/150deg, which caused ±180deg wrap snaps!). Only soft-guard
                #     extreme wrist swing (>78deg flexion/deviation).
                q_ha_delta = ((q_fa_new @ local_rest[ha]).inverted() @ wrot[ha]).normalized()
                hp = Vector((q_ha_delta.x, q_ha_delta.y, q_ha_delta.z)).dot(ax_h)
                qh_tw = Quaternion((q_ha_delta.w, ax_h.x * hp, ax_h.y * hp, ax_h.z * hp))
                qh_tw = qh_tw.normalized() if qh_tw.magnitude > 1e-6 else identity
                qh_sw = (q_ha_delta @ qh_tw.inverted()).normalized()
                if qh_sw.w < 0.0:
                    qh_sw = -qh_sw
                h_sw_ang = qh_sw.angle
                if h_sw_ang > math.radians(95.0) and h_sw_ang > 1e-5:
                    qh_sw_c = Quaternion(qh_sw.axis, math.radians(95.0))
                    q_ha_delta = (qh_sw_c @ qh_tw).normalized()
                pose[ha] = (pose[ha][0], q_ha_delta)
                wrot[ha] = (q_fa_new @ local_rest[ha] @ q_ha_delta).normalized()

        # 6. Exact continuously-unwrapped axial swing-twist distribution onto ForeTwist, UpArmTwist, and ThighTwist
        #    (unwraps continuously across ±180deg and latches cleanly at ±max_rad — ZERO 103.5deg ForeTwist1 snaps!)
        for tw_key, mode, parent_b, child_b, axis_in_child, max_rad, tb_axes in twist_drivers_precomp:
            if mode == 'child_follow':
                tw_raw = _axial_twist_angle(pose[child_b][1], axis_in_child, previous_twists.get(tw_key))
            else:
                tw_raw = _axial_twist_angle(pose[parent_b][1], axis_in_child, previous_twists.get(tw_key))
            previous_twists[tw_key] = tw_raw
            tw_clamped = max(-max_rad, min(max_rad, tw_raw))
            if tw_key in prev_twist_out:
                p_to = prev_twist_out[tw_key]
                max_tw6 = math.radians(28.0) * dt_30
                tw_ang = p_to + max(-max_tw6, min(max_tw6, tw_clamped - p_to))
            else:
                tw_ang = tw_clamped
            prev_twist_out[tw_key] = tw_ang
            for tb, frac, tb_axis in tb_axes:
                pose[tb] = (zero, Quaternion(tb_axis, tw_ang * frac).normalized() if abs(tw_ang) > 1e-5 else identity)

        if abs(comp.arm_abduct_deg) > 1e-6 or abs(comp.clavicle_spread_deg) > 1e-6:
            abduct_rad = math.radians(float(comp.arm_abduct_deg))
            clav_rad = math.radians(float(comp.clavicle_spread_deg))
            for _tag, _sign in (('L', 1.0), ('R', -1.0)):
                for _bkey, _ang in ((f'Bip001_{_tag}_Clavicle', clav_rad),
                                    (f'Bip001_{_tag}_UpperArm', abduct_rad)):
                    if abs(_ang) <= 1e-6:
                        continue
                    _b = bones.get(_bkey)
                    if _b is None or _b not in pose:
                        continue
                    _loc, _q = pose[_b]
                    _q_off = Quaternion(inverse_rests[_b] @ Vector((0.0, -_sign, 0.0)), _ang).normalized()
                    pose[_b] = (_loc, (_q_off @ _q).normalized())

        for b, output in output_bones:
            loc, q = pose[b]
            output.append((loc, q.normalized(), unit_scale))

    _ensure_hemisphere_continuity(tracks)
    return tracks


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


def _sample_body_direct_upstream(motion, plan, bones, frames, factor, in_place, bezier, comp: RetargetCompensation):
    """Original upstream Sasye/EIEM direct VMD retargeter (used when no source PMX is provided),
    upgraded with EndfieldAnimationImporter's 4-DOF Jacobian Leg IK & Toe IK (zero knee flips!)."""
    mapping, root, root_channels = plan.mapping, plan.root, plan.root_channels
    legs, twists, used = plan.legs, plan.twists, plan.used
    pelvis = bones.get('Bip001_Pelvis')
    spine = bones.get('Bip001_Spine')
    driven = set(mapping)
    if 'Bip001_Pelvis' in driven and spine:
        driven.add('Bip001_Spine')
    driven.update(child for _, child, _, _, _ in twists)
    affected = {bones[name] for name in driven}
    affected.update(b for _, _, _, chain in legs for b in chain[:3])
    affected.update(b for _, _, _, _, targets in twists for _, b in targets)
    if root_channels or (root is not None and abs(comp.hip_z_offset + comp.scene_z_offset) > 1e-6):
        affected.add(root)
    tracks = {bone.name: [] for bone in sorted(affected, key=lambda item: item.name)}
    if not tracks:
        return tracks
    needed = set(affected)
    for bone in list(needed):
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
    stance_aligns = _stance_alignments(bones)
    inverse_alignments = {name: correction.inverted() for name, correction in stance_aligns.items()}
    identity = Quaternion()
    zero = Vector((0, 0, 0))
    empty = (zero, identity)
    body_names = {bones[name]: name for name in driven}
    root_head = root.head_local - origin if root else zero
    translated = set(root_channels)
    for name, parent, toe, _ in legs:
        translated.update((name, parent, toe))
    input_tracks = [(name, motion.bones[name], name in translated) for name in used if name in motion.bones]
    bezier = lru_cache(maxsize=4096)(bezier)
    output_bones = [(bone, tracks[bone.name]) for bone in affected]
    unit_scale = Vector((1, 1, 1))
    z_shift = float(comp.scene_z_offset) + float(comp.hip_z_offset)

    previous_twists = {}
    for frame in frames:
        transforms = {name: _transform(track, frame, bezier, translate)
                      for name, track, translate in input_tracks}
        rotations = {}
        for name, sources in mapping.items():
            q = Quaternion()
            for source in sources:
                sample = transforms.get(source.lstrip('-'), empty)[1]
                q = q @ (sample.inverted() if source.startswith('-') else sample)
            rotations[name] = q
        twist_poses = {}
        for source, child, source_axis, axis, targets in twists:
            sample = transforms.get(source, empty)[1]
            angle = _axial_twist_angle(sample, source_axis, previous_twists.get(source))
            previous_twists[source] = angle
            rotations[child] = Quaternion(source_axis, angle) @ rotations.get(child, identity)
            for fraction, bone in targets:
                twist_poses[bone] = Quaternion(inverse_rests[bone] @ axis, angle * fraction)

        root_offset, root_rotation, foot_origin, base_q = _root_pose(
            transforms, origin, center_bind, groove_offset, factor, in_place)

        if abs(comp.arm_abduct_deg) > 1e-6 or abs(comp.clavicle_spread_deg) > 1e-6:
            abduct_rad = math.radians(float(comp.arm_abduct_deg))
            clav_rad = math.radians(float(comp.clavicle_spread_deg))
            for _tag, _sign in (('L', 1.0), ('R', -1.0)):
                if abs(clav_rad) > 1e-6 and f'Bip001_{_tag}_Clavicle' in rotations:
                    rotations[f'Bip001_{_tag}_Clavicle'] = (
                        Quaternion(Vector((0.0, -_sign, 0.0)), clav_rad) @ rotations[f'Bip001_{_tag}_Clavicle']
                    ).normalized()
                if abs(abduct_rad) > 1e-6 and f'Bip001_{_tag}_UpperArm' in rotations:
                    rotations[f'Bip001_{_tag}_UpperArm'] = (
                        Quaternion(Vector((0.0, -_sign, 0.0)), abduct_rad) @ rotations[f'Bip001_{_tag}_UpperArm']
                    ).normalized()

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
                    fq = rotations[name]
                    if comp.conjugate_fingers and 'Finger' in name:
                        hkey = 'Bip001_L_Hand' if '_L_Finger' in name else ('Bip001_R_Hand' if '_R_Finger' in name else None)
                        if hkey and hkey in stance_aligns:
                            fq = (stance_aligns[hkey] @ fq @ inverse_alignments[hkey]).normalized()
                    delta = inverse_rests[bone] @ fq @ rests[bone]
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

        # Authoritative EAI 4-DOF Leg IK + 2-DOF Toe IK (never overwrites Foot with Leg IK rot!)
        for name, parent, toe_name, (thigh, calf, foot, toe) in legs:
            toggle = motion.ik.get(name)
            if toggle and not toggle.enabled(frame):
                continue
            p, _q = transforms.get(name, empty)
            parent_p, parent_q = transforms.get(parent, empty)
            foot_offset = foot.head_local - origin
            target = foot_origin + base_q @ (foot_offset - ik_parent_offset + parent_p * factor +
                                             parent_q @ (ik_parent_offset + p * factor))
            hip_p, thigh_q = world(thigh)
            _, calf_q = world(calf)
            par_th_q = world(parents[thigh])[1] if parents[thigh] else identity
            # Convert into MMD-like identity-rest leg frame so X is exact hinge axis
            upper = calf.head_local - thigh.head_local
            lower = foot.head_local - calf.head_local
            hip_mmd = (par_th_q.inverted() @ thigh_q @ inverse_rests[thigh]).normalized()
            knee_mmd = (rests[thigh] @ thigh_q.inverted() @ calf_q @ inverse_rests[calf]).normalized()
            goal_mmd = par_th_q.inverted() @ (target - hip_p)
            new_hip_mmd, new_knee_mmd = _pmx_lib.solve_vmd_leg_eai(upper, lower, goal_mmd, hip_mmd, knee_mmd)
            aim(thigh, (par_th_q @ new_hip_mmd @ rests[thigh]).normalized())
            _, moved_th_q = world(thigh)
            aim(calf, (moved_th_q @ inverse_rests[thigh] @ new_knee_mmd @ rests[calf]).normalized())

            toe_toggle = motion.ik.get(toe_name)
            if toe and toe_name in used and (not toe_toggle or toe_toggle.enabled(frame)):
                toe_p, _ = transforms.get(toe_name, empty)
                ik_q = transforms.get(name, empty)[1]
                foot_target_q = base_q @ parent_q @ ik_q
                foot_to_toe = toe.head_local - foot.head_local
                toe_target = target + foot_target_q @ (foot_to_toe + toe_p * factor)
                ank_p, ank_q = world(foot)
                _, par_ank_q = world(calf)
                ank_mmd = (par_ank_q.inverted() @ ank_q @ inverse_rests[foot]).normalized()
                toe_goal_mmd = par_ank_q.inverted() @ (toe_target - ank_p)
                new_ank_mmd = _pmx_lib.solve_vmd_toe_eai(foot_to_toe, toe_goal_mmd, ank_mmd)
                aim(foot, (par_ank_q @ new_ank_mmd @ rests[foot]).normalized())

        if root is not None and abs(z_shift) > 1e-7:
            cur_loc, cur_rot = pose[root]
            parent_q = world(parents[root])[1] if parents[root] else identity
            root_local_basis = parent_q @ local_rest[root]
            pose[root] = (cur_loc + root_local_basis.inverted() @ Vector((0.0, 0.0, z_shift)), cur_rot)

        for bone, output in output_bones:
            loc, q = pose[bone]
            output.append((loc, q.normalized(), unit_scale))

    _ensure_hemisphere_continuity(tracks)
    return tracks


def sample_body(motion, plan, bones, frames, factor, in_place, bezier, compensation=None,
                source_pmx=None, partner_context=None, precomputed_pmx_poses=None,
                self_dick_local=None):
    """Retarget VMD motion into Endfield pose-bone samples.
    When `source_pmx` is available, uses the authoritative PMX 2.0/2.1 + EndfieldAnimationImporter
    pipeline with high-heel preservation, real twist bones, and contact-gated body calibration;
    otherwise falls back cleanly to the upstream Sasye/EIEM direct pipeline.
    """
    comp = compensation if compensation is not None else RetargetCompensation()
    if source_pmx is not None:
        return _sample_body_pmx_eai(
            motion, plan, bones, frames, factor, in_place, bezier, comp,
            source_pmx, precomputed_pmx_poses=precomputed_pmx_poses,
            partner_context=partner_context,
            self_dick_local=self_dick_local,
        )
    return _sample_body_direct_upstream(motion, plan, bones, frames, factor, in_place, bezier, comp)
