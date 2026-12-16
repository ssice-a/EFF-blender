"""Authoritative MMD PMX 2.0/2.1 skeleton parser and pose evaluator.

Follows:
  1. Official PMX 2.0/2.1 bone deformation specification:
     - Evaluates bones in exact (after_physics, deform_layer, bone_index) order
     - Parses & honors real PMX `ik_target`, `ik_loops`, `ik_limit_angle`, and
       per-link angle limits (`limit_min`, `limit_max`)
     - Evaluates grant-parents (`付与親` inherit_rot / inherit_pos) in deform
       order so deform bones (`左腕` <- `左腕+`, `左足D` <- `左足`) inherit
       POST-IK rotations cleanly while preserving their own FK keyframes
  2. `kevindaze/EndfieldAnimationImporter` (`native_vmd.h` & `vmd_leg_ik.h`):
     - `SolveVmdLeg`: 4-DOF damped Jacobian SVD (3-DOF free hip + 1-DOF X-axis
       knee hinge in [0, pi]), zero pole-vector flips or ankle clobbering
     - `SolveVmdToe`: 2-DOF damped ankle solver aiming ankle->toe at `つま先IK`
     - `activeGoal`: triggers leg/toe IK whenever the IK bone's ancestors have
       keys OR the leg's ancestor chain (e.g. `センター`) translates
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import re
import struct
import unicodedata

from mathutils import Euler, Quaternion, Vector


def _norm_name(name: str) -> str:
    return unicodedata.normalize('NFKC', name).strip()


def _pmx_pos_to_blender(pos) -> Vector:
    # PMX left-handed Y-up (X=left, Y=up, Z=back) -> Blender right-handed Z-up (X=left, Y=back, Z=up)
    # Matches upstream EIEM `eiem_vmd_retarget._position`.
    return Vector((float(pos[0]), float(pos[2]), float(pos[1])))


def _vmd_rot_to_blender(rot) -> Quaternion:
    x, y, z, w = rot
    if x == 0.0 and y == 0.0 and z == 0.0 and w == 0.0:
        return Quaternion()
    q = Quaternion((w, -x, -z, -y))
    return q.normalized() if q.magnitude > 1e-8 else Quaternion()


_ZERO_V = Vector((0.0, 0.0, 0.0))
_IDENT_Q = Quaternion()


def _sample_vmd_track(track, frame: float, bezier, translate: bool = True):
    first, second, phase = track.interval(frame)
    a, qa, _ = first
    b, qb, interp = second
    if translate:
        if phase and a != b:
            ax, ay, az = a
            bx, by, bz = b
            ox = ax + (bx - ax) * bezier(interp, 0, phase) if ax != bx else ax
            oy = ay + (by - ay) * bezier(interp, 1, phase) if ay != by else ay
            oz = az + (bz - az) * bezier(interp, 2, phase) if az != bz else az
            pos = Vector((ox, oz, oy))
        else:
            pos = Vector((a[0], a[2], a[1]))
    else:
        pos = _ZERO_V
    if qa == qb or not phase:
        if qa == (0.0, 0.0, 0.0, 1.0) or qa == (0.0, 0.0, 0.0, 0.0):
            return pos, _IDENT_Q
        return pos, _vmd_rot_to_blender(qa)
    q = _vmd_rot_to_blender(qa)
    q = q.slerp(_vmd_rot_to_blender(qb), bezier(interp, 3, phase))
    return pos, q


# ---------------------------------------------------------------------------
# Exact Python port of `kevindaze/EndfieldAnimationImporter/src/vmd_leg_ik.h`
# ---------------------------------------------------------------------------

def _v_add(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _v_sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _v_scale(a, s):
    return (a[0] * s, a[1] * s, a[2] * s)


def _v_dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _v_cross(a, b):
    return (a[1] * b[2] - a[2] * b[1],
            a[2] * b[0] - a[0] * b[2],
            a[0] * b[1] - a[1] * b[0])


def _v_len(a):
    return math.sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2])


def _q_mul(a, b):
    # Tuples in (w, x, y, z)
    aw, ax, ay, az = a
    bw, bx, by, bz = b
    return (
        aw * bw - ax * bx - ay * by - az * bz,
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
    )


def _q_unit(q):
    n = math.sqrt(q[0] * q[0] + q[1] * q[1] + q[2] * q[2] + q[3] * q[3])
    if n < 1e-12:
        return (1.0, 0.0, 0.0, 0.0)
    inv = 1.0 / n
    return (q[0] * inv, q[1] * inv, q[2] * inv, q[3] * inv)


def _q_rot(q, v):
    w, qx, qy, qz = q
    vx, vy, vz = v
    tx = 2.0 * (qy * vz - qz * vy)
    ty = 2.0 * (qz * vx - qx * vz)
    tz = 2.0 * (qx * vy - qy * vx)
    return (
        vx + w * tx + (qy * tz - qz * ty),
        vy + w * ty + (qz * tx - qx * tz),
        vz + w * tz + (qx * ty - qy * tx),
    )


def _rot_vec(angular):
    mag = _v_len(angular)
    if mag < 1e-12:
        return (1.0, 0.0, 0.0, 0.0)
    s = math.sin(mag * 0.5) / mag
    return (math.cos(mag * 0.5), angular[0] * s, angular[1] * s, angular[2] * s)


def _damped_leg_step(columns, error):
    # Exact 3x3 Gram Jacobi eigen-decomposition from vmd_leg_ik.h:DampedLegStep (scalar unrolled)
    c0x, c0y, c0z = columns[0]
    c1x, c1y, c1z = columns[1]
    c2x, c2y, c2z = columns[2]
    c3x, c3y, c3z = columns[3]
    g00 = c0x * c0x + c1x * c1x + c2x * c2x + c3x * c3x
    g01 = c0x * c0y + c1x * c1y + c2x * c2y + c3x * c3y
    g02 = c0x * c0z + c1x * c1z + c2x * c2z + c3x * c3z
    g11 = c0y * c0y + c1y * c1y + c2y * c2y + c3y * c3y
    g12 = c0y * c0z + c1y * c1z + c2y * c2z + c3y * c3z
    g22 = c0z * c0z + c1z * c1z + c2z * c2z + c3z * c3z

    a00 = a11 = a22 = 1.0
    a01 = a02 = a10 = a12 = a20 = a21 = 0.0
    sqrt = math.sqrt
    for _ in range(9):
        if (g01 if g01 >= 0.0 else -g01) < 1e-10 and (g02 if g02 >= 0.0 else -g02) < 1e-10 and (g12 if g12 >= 0.0 else -g12) < 1e-10:
            break
        if g01 > 1e-15 or g01 < -1e-15:
            slope = (g11 - g00) / (2.0 * g01)
            aslp = slope if slope >= 0.0 else -slope
            tan = (1.0 if slope >= 0.0 else -1.0) / (aslp + sqrt(1.0 + aslp * aslp))
            cos = 1.0 / sqrt(1.0 + tan * tan)
            sin = tan * cos
            g00 -= tan * g01
            g11 += tan * g01
            g01 = 0.0
            g02, g12 = cos * g02 - sin * g12, sin * g02 + cos * g12
            a00, a01 = cos * a00 - sin * a01, sin * a00 + cos * a01
            a10, a11 = cos * a10 - sin * a11, sin * a10 + cos * a11
            a20, a21 = cos * a20 - sin * a21, sin * a20 + cos * a21
        if g02 > 1e-15 or g02 < -1e-15:
            slope = (g22 - g00) / (2.0 * g02)
            aslp = slope if slope >= 0.0 else -slope
            tan = (1.0 if slope >= 0.0 else -1.0) / (aslp + sqrt(1.0 + aslp * aslp))
            cos = 1.0 / sqrt(1.0 + tan * tan)
            sin = tan * cos
            g00 -= tan * g02
            g22 += tan * g02
            g02 = 0.0
            g01, g12 = cos * g01 - sin * g12, sin * g01 + cos * g12
            a00, a02 = cos * a00 - sin * a02, sin * a00 + cos * a02
            a10, a12 = cos * a10 - sin * a12, sin * a10 + cos * a12
            a20, a22 = cos * a20 - sin * a22, sin * a20 + cos * a22
        if g12 > 1e-15 or g12 < -1e-15:
            slope = (g22 - g11) / (2.0 * g12)
            aslp = slope if slope >= 0.0 else -slope
            tan = (1.0 if slope >= 0.0 else -1.0) / (aslp + sqrt(1.0 + aslp * aslp))
            cos = 1.0 / sqrt(1.0 + tan * tan)
            sin = tan * cos
            g11 -= tan * g12
            g22 += tan * g12
            g12 = 0.0
            g01, g02 = cos * g01 - sin * g02, sin * g01 + cos * g02
            a01, a02 = cos * a01 - sin * a02, sin * a01 + cos * a02
            a11, a12 = cos * a11 - sin * a12, sin * a11 + cos * a12
            a21, a22 = cos * a21 - sin * a22, sin * a21 + cos * a22

    max_step = 0.7853981633974483  # pi / 4
    ex, ey, ez = error
    cl0 = sqrt(c0x * c0x + c0y * c0y + c0z * c0z)
    cl1 = sqrt(c1x * c1x + c1y * c1y + c1z * c1z)
    cl2 = sqrt(c2x * c2x + c2y * c2y + c2z * c2z)
    cl3 = sqrt(c3x * c3x + c3y * c3y + c3z * c3z)
    u0 = u1 = u2 = u3 = 0.0
    for ev, dx, dy, dz in ((g00, a00, a10, a20), (g11, a01, a11, a21), (g22, a02, a12, a22)):
        if ev <= 1e-14:
            continue
        inv_s = 1.0 / sqrt(ev)
        projected = (dx * ex + dy * ey + dz * ez) * inv_s
        v0 = (dx * c0x + dy * c0y + dz * c0z) * inv_s
        v1 = (dx * c1x + dy * c1y + dz * c1z) * inv_s
        v2 = (dx * c2x + dy * c2y + dz * c2z) * inv_s
        v3 = (dx * c3x + dy * c3y + dz * c3z) * inv_s
        sensitivity = (
            (v0 if v0 >= 0.0 else -v0) * cl0
            + (v1 if v1 >= 0.0 else -v1) * cl1
            + (v2 if v2 >= 0.0 else -v2) * cl2
            + (v3 if v3 >= 0.0 else -v3) * cl3
        ) * inv_s
        p0 = v0 * projected
        p1 = v1 * projected
        p2 = v2 * projected
        p3 = v3 * projected
        ap0 = p0 if p0 >= 0.0 else -p0
        ap1 = p1 if p1 >= 0.0 else -p1
        ap2 = p2 if p2 >= 0.0 else -p2
        ap3 = p3 if p3 >= 0.0 else -p3
        largest = ap0
        if ap1 > largest:
            largest = ap1
        if ap2 > largest:
            largest = ap2
        if ap3 > largest:
            largest = ap3
        limit = max_step / (sensitivity if sensitivity > 1.0 else 1.0)
        scale = 0.8 * ((limit / largest) if largest > limit else 1.0)
        u0 += scale * p0
        u1 += scale * p1
        u2 += scale * p2
        u3 += scale * p3
    au0 = u0 if u0 >= 0.0 else -u0
    au1 = u1 if u1 >= 0.0 else -u1
    au2 = u2 if u2 >= 0.0 else -u2
    au3 = u3 if u3 >= 0.0 else -u3
    largest = au0
    if au1 > largest:
        largest = au1
    if au2 > largest:
        largest = au2
    if au3 > largest:
        largest = au3
    if largest > max_step:
        s = max_step / (max_step + largest)
        return [u0 * s, u1 * s, u2 * s, u3 * s]
    return [u0, u1, u2, u3]


def _knee_flexion(q_tuple, min_flex: float = 0.0, max_flex: float = math.pi) -> float:
    w, x, _y, _z = q_tuple
    if w < 0.0:
        w, x = -w, -x
    return max(min_flex, min(max_flex, 2.0 * math.atan2(x, w)))


def solve_vmd_leg_eai(upper_v: Vector, lower_v: Vector, goal_v: Vector,
                      hip_q: Quaternion, knee_q: Quaternion,
                      min_flex: float = 0.0, max_flex: float = math.pi) -> tuple[Quaternion, Quaternion]:
    """Exact analytical Law-of-Cosines 2-bone leg IK + damped 4-DOF polish.
    Free 3-DOF hip + 1-DOF X-axis knee hinge in [min_flex, max_flex] (Blender +X bends shin back +Y).
    Eliminates straight-knee Jacobian singularity deadlocks on forward steps, kicks, and deep sits
    while preserving continuous FK hip axial twist (zero nullspace leg jitter!).
    """
    u = (upper_v.x, upper_v.y, upper_v.z)
    l = (lower_v.x, lower_v.y, lower_v.z)
    u_len = _v_len(u)
    l_len = _v_len(l)
    chain_len = u_len + l_len
    if not math.isfinite(chain_len) or chain_len < 1e-6 or u_len < 1e-6 or l_len < 1e-6:
        return hip_q, knee_q
    inv_len = 1.0 / chain_len
    y = _v_scale(u, 1.0 / u_len)
    x = (1.0, 0.0, 0.0)
    z = _v_cross(x, y)
    z_len = _v_len(z)
    if z_len > 1e-6:
        z = _v_scale(z, 1.0 / z_len)
    upper = _v_scale(u, inv_len)
    lower = _v_scale(l, inv_len)
    goal = (goal_v.x * inv_len, goal_v.y * inv_len, goal_v.z * inv_len)

    # Exact closed-form knee flexion angle for |upper + Rx(fl)*lower| = |goal|:
    #   |upper + Rx(fl)*lower|^2 = |upper|^2 + |lower|^2 + 2*(ux*lx + A*cos(fl) + B*sin(fl))
    # where A = uy*ly + uz*lz, B = uz*ly - uy*lz  (positive fl around +X rotates -Z toward +Y).
    d_goal = _v_len(goal)
    un2 = upper[0] * upper[0] + upper[1] * upper[1] + upper[2] * upper[2]
    ln2 = lower[0] * lower[0] + lower[1] * lower[1] + lower[2] * lower[2]
    a_coef = upper[1] * lower[1] + upper[2] * lower[2]
    b_coef = upper[2] * lower[1] - upper[1] * lower[2]
    r_coef = math.hypot(a_coef, b_coef)
    if r_coef > 1e-8:
        phi = math.atan2(b_coef, a_coef)
        cos_val = max(-1.0, min(1.0, (d_goal * d_goal - un2 - ln2 - 2.0 * upper[0] * lower[0]) / (2.0 * r_coef)))
        fl_exact = max(min_flex, min(max_flex, phi + math.acos(cos_val)))
    else:
        fl_exact = max(min_flex, min(max_flex, _knee_flexion((knee_q.w, knee_q.x, knee_q.y, knee_q.z), min_flex, max_flex)))

    # Analytical shortest-arc hip alignment keeping FK hip axial twist around the thigh-to-ankle chord!
    hip_in = (hip_q.w, hip_q.x, hip_q.y, hip_q.z)
    kn_exact = _rot_vec((fl_exact, 0.0, 0.0))
    tip_local = _v_add(upper, _q_rot(kn_exact, lower))
    tip_fk = _q_rot(hip_in, tip_local)
    tip_fk_len = _v_len(tip_fk)
    if tip_fk_len > 1e-6 and d_goal > 1e-6:
        v_from = Vector(tip_fk) / tip_fk_len
        v_to = Vector(goal) / d_goal
        q_swing = v_from.rotation_difference(v_to)
        q_hip_seed = (q_swing @ hip_q).normalized()
        hip_seed = (q_hip_seed.w, q_hip_seed.x, q_hip_seed.y, q_hip_seed.z)
    else:
        hip_seed = hip_in

    # Quick residual check + brief damped polish only if any numerical residual remains
    tip_check = _v_add(_q_rot(hip_seed, upper), _q_rot(_q_mul(hip_seed, kn_exact), lower))
    if _v_len(_v_sub(goal, tip_check)) < 1e-4 or fl_exact <= min_flex + 1e-6 or fl_exact >= max_flex - 1e-6:
        return Quaternion(hip_seed).normalized(), Quaternion(kn_exact).normalized()

    hip_c = hip_seed
    fl = fl_exact
    kn_c = kn_exact
    for iteration in range(8):
        center = _q_rot(hip_c, upper)
        hk = _q_mul(hip_c, kn_c)
        tip = _v_add(center, _q_rot(hk, lower))
        err = _v_sub(goal, tip)
        dist = _v_len(err)
        if dist < 1e-4:
            break
        if dist > 0.25:
            err = _v_scale(err, 0.25 / dist)
        x_axis = _q_rot(hip_c, x)
        jac = (
            _v_cross(x_axis, tip),
            _v_cross(_q_rot(hip_c, y), tip),
            _v_cross(_q_rot(hip_c, z), tip),
            _v_cross(x_axis, _v_sub(tip, center)),
        )
        angles = _damped_leg_step(jac, err)
        next_flex = max(min_flex, min(max_flex, fl + angles[3]))
        if next_flex != fl + angles[3]:
            delta_k = next_flex - fl
            rem_err = _v_sub(err, _v_scale(jac[3], delta_k))
            angles = _damped_leg_step((jac[0], jac[1], jac[2], (0.0, 0.0, 0.0)), rem_err)
            angles[3] = delta_k
        twist = _v_add(_v_scale(x, angles[0]), _v_add(_v_scale(y, angles[1]), _v_scale(z, angles[2])))
        hip_c = _q_unit(_q_mul(hip_c, _rot_vec(twist)))
        fl += angles[3]
        kn_c = _rot_vec((fl, 0.0, 0.0))
        if max(_v_len(twist), abs(angles[3])) < 5e-4:
            break
    return Quaternion(hip_c).normalized(), Quaternion(kn_c).normalized()


def solve_vmd_toe_eai(tail_v: Vector, goal_v: Vector, ankle_q: Quaternion) -> Quaternion:
    """2-DOF damped ankle toe-IK solver with smooth delta-space anatomical limits.
    Preserves explicit VMD FK ankle turnout/roll and allows full kneeling/pointe plantarflexion (<=95deg)
    while smoothly preventing backward shin fold-through without hard Euler cliff pops!"""
    t = (tail_v.x, tail_v.y, tail_v.z)
    length = _v_len(t)
    if not math.isfinite(length) or length < 1e-6:
        return ankle_q
    inv_len = 1.0 / length
    y = _v_scale(t, inv_len)
    x = (1.0, 0.0, 0.0)
    z = _v_cross(x, y)
    z_len = _v_len(z)
    if z_len > 1e-6:
        z = _v_scale(z, 1.0 / z_len)
    goal = (goal_v.x * inv_len, goal_v.y * inv_len, goal_v.z * inv_len)
    ankle = (ankle_q.w, ankle_q.x, ankle_q.y, ankle_q.z)
    zero3 = (0.0, 0.0, 0.0)
    for it_t in range(8):
        tip = _q_rot(ankle, y)
        err = _v_sub(goal, tip)
        dist = _v_len(err)
        if it_t >= 1 and dist < 2e-4:
            break
        if dist > 0.5:
            err = _v_scale(err, 0.5 / dist)
        angles = _damped_leg_step((
            _v_cross(_q_rot(ankle, x), tip), zero3,
            _v_cross(_q_rot(ankle, z), tip), zero3,
        ), err)
        twist = _v_add(_v_scale(x, angles[0]), _v_scale(z, angles[2]))
        ankle = _q_unit(_q_mul(ankle, _rot_vec(twist)))
        if it_t >= 2 and abs(angles[0]) < 5e-4 and abs(angles[2]) < 5e-4:
            break
    solved_q = Quaternion(ankle).normalized()
    # Clamp ONLY the IK delta relative to FK ankle_q (never overriding explicit VMD FK ankle turnout/roll!)
    fk_q = ankle_q.normalized()
    ik_delta = (fk_q.inverted() @ solved_q).normalized()
    if ik_delta.w < 0.0:
        ik_delta = -ik_delta
    eul = ik_delta.to_euler('XYZ')
    dorsi_min = math.radians(-42.0)
    plantar_max = math.radians(95.0)
    roll_max = math.radians(32.0)
    yaw_max = math.radians(40.0)
    # Smooth C1 rolloff if toe_ik behind heel tries to fold foot backward past -52deg dorsiflexion
    if eul.x < math.radians(-52.0):
        u = max(0.0, min(1.0, (eul.x - math.radians(-98.0)) / math.radians(46.0)))
        fade = u * u * (3.0 - 2.0 * u)
        clamped_d = Euler((dorsi_min, max(-roll_max, min(roll_max, eul.y)), max(-yaw_max, min(yaw_max, eul.z))), 'XYZ').to_quaternion().normalized()
        return (fk_q @ Quaternion().slerp(clamped_d, fade)).normalized()
    cx = max(dorsi_min, min(plantar_max, eul.x))
    cy = max(-roll_max, min(roll_max, eul.y))
    cz = max(-yaw_max, min(yaw_max, eul.z))
    if cx != eul.x or cy != eul.y or cz != eul.z:
        clamped_d = Euler((cx, cy, cz), 'XYZ').to_quaternion().normalized()
        return (fk_q @ clamped_d).normalized()
    return solved_q


# ---------------------------------------------------------------------------
# PMX 2.0/2.1 Data Structures & Binary Parser
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PmxIkLink:
    bone_idx: int
    has_limit: bool
    # Blender right-handed Z-up Euler XYZ radians (converted from PMX left-handed Y-up radians)
    limit_min: tuple[float, float, float] = (0.0, 0.0, 0.0)
    limit_max: tuple[float, float, float] = (0.0, 0.0, 0.0)


@dataclass
class PmxBone:
    index: int
    name: str
    en: str
    pos: Vector  # Blender Z-up PMX units
    parent: int
    flags: int
    inherit_rot: bool
    inherit_pos: bool
    inherit_parent: int | None
    inherit_rate: float
    deform_layer: int = 0
    ik_target: int | None = None
    ik_loops: int = 0
    ik_limit_angle: float = 0.0
    ik_links: tuple[int, ...] = ()
    ik_link_specs: tuple[PmxIkLink, ...] = ()


@dataclass
class PmxSkeleton:
    path: str
    name_jp: str
    name_en: str
    bones: list[PmxBone]
    by_name: dict[str, int] = field(default_factory=dict)
    # Precomputed canonical geometry in Blender Z-up PMX units
    leg_length: float = 10.62420198
    shoulder_width: float = 2.72
    hip_width: float = 2.0
    torso_height: float = 4.9
    arm_length: float = 5.2
    upper_arm_length: float = 2.6
    forearm_length: float = 2.5
    hips_from_center: Vector = field(default_factory=lambda: Vector((0.0, -0.51217, 4.74919)))
    groove_from_center: Vector = field(default_factory=lambda: Vector((0.0, 0.0, 0.2)))
    foot_from_ik_parent: Vector = field(default_factory=lambda: Vector((0.0, 0.0, 0.79506)))
    stance_dirs: dict[str, Vector] = field(default_factory=dict)
    hand_frames: dict[str, tuple[Vector, Vector]] = field(default_factory=dict)
    # Ordered by exact MMD deformation order: (after_physics, deform_layer, bone_index)
    eval_indices: tuple[int, ...] = ()
    # Fast children & grant-child maps within eval_indices
    children_map: dict[int, tuple[int, ...]] = field(default_factory=dict)
    grant_children_map: dict[int, tuple[int, ...]] = field(default_factory=dict)
    arm_ik_bone_indices: dict[str, int] = field(default_factory=dict)
    leg_ik_bone_indices: dict[str, int] = field(default_factory=dict)
    toe_ik_bone_indices: dict[str, int] = field(default_factory=dict)
    pelvis_ik_bone_idx: int | None = None
    # Measured per-segment cross-section surface radii (r_side, r_front, r_back) in PMX units
    segment_radii: dict[str, tuple[float, float, float]] = field(default_factory=dict)

    def pos(self, name: str) -> Vector | None:
        idx = self.by_name.get(_norm_name(name))
        return self.bones[idx].pos if idx is not None else None


# Known arm/hand IK bone name aliases across MMD rigs (JP, EN, Shark, Baltimore, Sizing, CustomGirl)
ARM_IK_CANDIDATES = {
    'L': ('左腕IK', '左手IK', '左手首IK', 'IKLeftArm', '左腕切りIK', '左新規ボーン4'),
    'R': ('右腕IK', '右手IK', '右手首IK', 'IKRightArm', '右腕切りIK', '右新規ボーン4'),
}
ELBOW_IK_CANDIDATES = {
    'L': ('左ひじIK',),
    'R': ('右ひじIK',),
}


def read_pmx_skeleton(path: str | Path) -> PmxSkeleton:
    """Parse bones, deform layers, grant-parents, and FULL IK specs from a PMX 2.0/2.1 file."""
    p = Path(path)
    data = p.read_bytes()
    if len(data) < 16 or data[:4] != b'PMX ':
        raise ValueError(f'Not a PMX file: {path}')
    off = 4
    _ver, globs_count = struct.unpack_from('<fB', data, off)
    off += 5
    globs = list(data[off:off + globs_count])
    off += globs_count
    encoding = 'utf-16-le' if globs[0] == 0 else 'utf-8'
    add_uv = globs[1]
    v_sz, t_sz, _m_sz, b_sz = globs[2:6]

    def read_text() -> str:
        nonlocal off
        ln, = struct.unpack_from('<i', data, off)
        off += 4
        s = data[off:off + ln].decode(encoding, errors='replace')
        off += ln
        return s

    def read_idx(sz: int, signed: bool = True) -> int:
        nonlocal off
        fmt = (('<b', '<h', '<i') if signed else ('<B', '<H', '<I'))[0 if sz == 1 else (1 if sz == 2 else 2)]
        val, = struct.unpack_from(fmt, data, off)
        off += sz
        return val

    name_jp = _norm_name(read_text())
    name_en = _norm_name(read_text())
    _cjp = read_text()
    _cen = read_text()

    # Sample ~6000 vertices while advancing past the vertex block to measure exact body cross-section radii
    v_count, = struct.unpack_from('<i', data, off)
    off += 4
    base_v = 32 + 16 * add_uv
    bfmt = ('<b', '<h', '<i')[0 if b_sz == 1 else (1 if b_sz == 2 else 2)]
    v_step = max(1, v_count // 6000) if v_count > 0 else 1
    sampled_verts: dict[int, list[Vector]] = {}
    for vi in range(v_count):
        take = (vi % v_step == 0)
        if take:
            vx, vy, vz = struct.unpack_from('<3f', data, off)
        off += base_v
        wt = data[off]
        off += 1
        dom_b = -1
        if wt == 0:
            if take:
                dom_b, = struct.unpack_from(bfmt, data, off)
            off += b_sz
        elif wt == 1:
            if take:
                b0, = struct.unpack_from(bfmt, data, off)
                b1, = struct.unpack_from(bfmt, data, off + b_sz)
                w0, = struct.unpack_from('<f', data, off + 2 * b_sz)
                dom_b = b0 if w0 >= 0.5 else b1
            off += 2 * b_sz + 4
        elif wt in (2, 4):
            if take:
                b0, = struct.unpack_from(bfmt, data, off)
                b1, = struct.unpack_from(bfmt, data, off + b_sz)
                b2, = struct.unpack_from(bfmt, data, off + 2 * b_sz)
                b3, = struct.unpack_from(bfmt, data, off + 3 * b_sz)
                ws = struct.unpack_from('<4f', data, off + 4 * b_sz)
                bs = (b0, b1, b2, b3)
                mi = 0
                if ws[1] > ws[mi]: mi = 1
                if ws[2] > ws[mi]: mi = 2
                if ws[3] > ws[mi]: mi = 3
                dom_b = bs[mi]
            off += 4 * b_sz + 16
        elif wt == 3:
            if take:
                b0, = struct.unpack_from(bfmt, data, off)
                b1, = struct.unpack_from(bfmt, data, off + b_sz)
                w0, = struct.unpack_from('<f', data, off + 2 * b_sz)
                dom_b = b0 if w0 >= 0.5 else b1
            off += 2 * b_sz + 40
        else:
            raise ValueError(f'Unknown PMX skinning weight type {wt} in {path}')
        off += 4
        if take and dom_b >= 0:
            sampled_verts.setdefault(dom_b, []).append(Vector((vx, vz, vy)))

    # Skip faces
    f_count, = struct.unpack_from('<i', data, off)
    off += 4 + f_count * v_sz

    # Skip textures
    t_count, = struct.unpack_from('<i', data, off)
    off += 4
    for _ in range(t_count):
        read_text()

    # Skip materials
    m_count, = struct.unpack_from('<i', data, off)
    off += 4
    for _ in range(m_count):
        read_text()
        read_text()
        off += 16 + 12 + 4 + 12 + 1 + 16 + 4 + t_sz + t_sz + 1
        toon_flag = data[off]
        off += 1 + (1 if toon_flag == 1 else t_sz)
        read_text()
        off += 4

    # Parse bones (full PMX 2.0/2.1 specification)
    b_count, = struct.unpack_from('<i', data, off)
    off += 4
    bones: list[PmxBone] = []
    by_name: dict[str, int] = {}
    for idx in range(b_count):
        b_jp = _norm_name(read_text())
        b_en = _norm_name(read_text())
        raw_pos = struct.unpack_from('<3f', data, off)
        off += 12
        parent = read_idx(b_sz, True)
        layer, flags = struct.unpack_from('<iH', data, off)
        off += 6
        if flags & 0x0001:
            read_idx(b_sz, True)
        else:
            off += 12
        inh_rot = bool(flags & 0x0100)
        inh_pos = bool(flags & 0x0200)
        inh_parent = None
        inh_rate = 0.0
        if inh_rot or inh_pos:
            inh_parent = read_idx(b_sz, True)
            inh_rate, = struct.unpack_from('<f', data, off)
            off += 4
        if flags & 0x0400:
            off += 12
        if flags & 0x0800:
            off += 24
        if flags & 0x2000:
            off += 4
        ik_target = None
        ik_loops = 0
        ik_limit_angle = 0.0
        ik_links: list[int] = []
        ik_link_specs: list[PmxIkLink] = []
        if flags & 0x0020:
            ik_target = read_idx(b_sz, True)
            ik_loops, ik_limit_angle = struct.unpack_from('<if', data, off)
            off += 8
            lc, = struct.unpack_from('<i', data, off)
            off += 4
            for _ in range(lc):
                l_idx = read_idx(b_sz, True)
                has_lim = bool(data[off])
                off += 1
                if has_lim:
                    pmx_min = struct.unpack_from('<3f', data, off)
                    pmx_max = struct.unpack_from('<3f', data, off + 12)
                    off += 24
                    # Orientation-reversing permutation (x,y,z)->(x,z,y) negates pseudovector angles:
                    # bl_x = -pmx_x, bl_y = -pmx_z, bl_z = -pmx_y
                    bl_min = (-float(pmx_max[0]), -float(pmx_max[2]), -float(pmx_max[1]))
                    bl_max = (-float(pmx_min[0]), -float(pmx_min[2]), -float(pmx_min[1]))
                else:
                    bl_min = (0.0, 0.0, 0.0)
                    bl_max = (0.0, 0.0, 0.0)
                ik_links.append(l_idx)
                ik_link_specs.append(PmxIkLink(l_idx, has_lim, bl_min, bl_max))
        bone = PmxBone(
            index=idx, name=b_jp, en=b_en, pos=_pmx_pos_to_blender(raw_pos),
            parent=parent, flags=flags, inherit_rot=inh_rot, inherit_pos=inh_pos,
            inherit_parent=inh_parent, inherit_rate=inh_rate, deform_layer=layer,
            ik_target=ik_target, ik_loops=ik_loops, ik_limit_angle=float(ik_limit_angle),
            ik_links=tuple(ik_links), ik_link_specs=tuple(ik_link_specs),
        )
        bones.append(bone)
        if b_jp and b_jp not in by_name:
            by_name[b_jp] = idx

    skel = PmxSkeleton(path=str(p), name_jp=name_jp, name_en=name_en, bones=bones, by_name=by_name)
    _compute_geometry(skel, sampled_verts)
    return skel


def _compute_geometry(skel: PmxSkeleton, sampled_verts: dict[int, list[Vector]] | None = None) -> None:
    def p(name):
        return skel.pos(name)

    legs = []
    for side in ('左', '右'):
        th, kn, an = p(side + '足'), p(side + 'ひざ'), p(side + '足首')
        if th and kn and an:
            legs.append((kn - th).length + (an - kn).length)
    if legs:
        skel.leg_length = sum(legs) / len(legs)

    la, ra = p('左腕'), p('右腕')
    if la and ra:
        skel.shoulder_width = (la - ra).length
    ll, rl = p('左足'), p('右足')
    if ll and rl:
        skel.hip_width = (ll - rl).length
    if la and ll:
        skel.torso_height = max(1e-3, la.z - ll.z)

    le, lw = p('左ひじ'), p('左手首')
    if la and le and lw:
        skel.upper_arm_length = (le - la).length
        skel.forearm_length = (lw - le).length
        skel.arm_length = skel.upper_arm_length + skel.forearm_length

    pc = p('センター')
    pg = p('グルーブ')
    ph = p('下半身') or p('腰')
    if pc and ph:
        skel.hips_from_center = ph - pc
    if pc and pg:
        skel.groove_from_center = pg - pc
    pa = p('左足首')
    pikp = p('左足IK親')
    if pa:
        skel.foot_from_ik_parent = (pa - pikp) if pikp else Vector((0.0, 0.0, max(0.0, pa.z)))

    def add_dir(bip_name: str, a_name: str, b_name: str):
        a, b = p(a_name), p(b_name)
        if a is not None and b is not None and (b - a).length_squared > 1e-10:
            skel.stance_dirs[bip_name] = (b - a).normalized()

    add_dir('Bip001_Spine', '上半身', '上半身2')
    add_dir('Bip001_Spine2', '上半身2', '首')
    add_dir('Bip001_Neck', '首', '頭')
    for side, tag in (('左', 'L'), ('右', 'R')):
        add_dir(f'Bip001_{tag}_Clavicle', side + '肩', side + '腕')
        add_dir(f'Bip001_{tag}_UpperArm', side + '腕', side + 'ひじ')
        add_dir(f'Bip001_{tag}_Forearm', side + 'ひじ', side + '手首')
        hw, hm, hi, hl = p(side + '手首'), p(side + '中指1'), p(side + '人指1'), p(side + '小指1')
        if hw and hm and hi and hl:
            fwd = hm - hw
            lat = hi - hl
            if fwd.cross(lat).length_squared > 1e-10:
                skel.hand_frames[f'Bip001_{tag}_Hand'] = (fwd.normalized(), lat.normalized())

    # Identify canonical Leg, Toe, and Arm IK bones on this PMX
    for side_en, side_jp in (('L', '左'), ('R', '右')):
        lik = skel.by_name.get(side_jp + '足IK')
        if lik is not None and skel.bones[lik].ik_target is not None:
            skel.leg_ik_bone_indices[side_en] = lik
        tik = skel.by_name.get(side_jp + 'つま先IK')
        if tik is not None and skel.bones[tik].ik_target is not None:
            skel.toe_ik_bone_indices[side_en] = tik
        for cand in ARM_IK_CANDIDATES[side_en]:
            aik = skel.by_name.get(_norm_name(cand))
            if aik is not None and skel.bones[aik].ik_target is not None:
                skel.arm_ik_bone_indices[side_en] = aik
                break
        if side_en not in skel.arm_ik_bone_indices:
            wrist = skel.by_name.get(side_jp + '手首')
            links = {skel.by_name.get(side_jp + name) for name in ('腕', 'ひじ')}
            candidates = [b.index for b in skel.bones if wrist is not None
                          and b.ik_target == wrist and None not in links
                          and links.issubset(b.ik_links)]
            if len(candidates) == 1:
                skel.arm_ik_bone_indices[side_en] = candidates[0]

    # Identify pelvic soft-body IK bone (e.g. `チンポIK` driving `Dick Auto` on Maran/Daiki/SinSack_1822)
    for cand in ('チンポIK', 'チンポＩＫ', 'チンポ亀頭IK', 'チンポ先端IK', 'Dick IK', 'Dick_IK', 'ちんIK', 'ちんＩＫ'):
        pik = skel.by_name.get(_norm_name(cand))
        if pik is not None and skel.bones[pik].ik_target is not None and skel.bones[pik].ik_link_specs:
            skel.pelvis_ik_bone_idx = pik
            break

    # Collect compact structural bone set (body + limbs + IK chains + grant parents + ancestors)
    core_names = {
        '全ての親', 'センター', 'グルーブ', 'グルーブ+', '腰', '腰キャンセル左', '腰キャンセル右',
        '下半身', '上半身', '上半身1', '上半身1.5', '+上半身1.5', '上半身2', '+上半身2', '上半身3', '首', '頭',
        '左肩P', '左肩P+', '左肩', '左肩+', '左肩C', '左腕', '左腕+', '左腕捩', '左ひじ', '左ひじ+', '左手捩', '左手首', '左手首+', '左中指1',
        '右肩P', '右肩P+', '右肩', '右肩+', '右肩C', '右腕', '右腕+', '右腕捩', '右ひじ', '右ひじ+', '右手捩', '右手首', '右手首+', '右中指1',
        '左足', '左足D', '左ひざ', '左ひざD', '左足首', '左足首D', '左つま先', 'Toe L', '左足IK', '左足IK親', '左つま先IK',
        '右足', '右足D', '右ひざ', '右ひざD', '右足首', '右足首D', '右つま先', 'Toe R', '右足IK', '右足IK親', '右つま先IK',
        'Dick', 'Dick Auto', 'Dick Auto End', 'Dick start', 'チンポIK', 'Ball_L', 'Ball_R',
        'Dick_01', 'Dick_02', 'Dick_03', 'Dick_04', 'Dick_05', 'Dick_06', 'Dick_07', 'Dick_08', 'Dick_End',
        'Dick1', 'Dick2', 'Dick3', 'Dick4', 'Dick5', 'Dick6',
        '軸1', '軸2', '軸3', '軸4', '軸5', '軸6',
        'ちん1', 'ちん2', 'ちん3', 'ちん4', 'ちん5', 'ちんこ', 'チンコ',
        'チンポ親', 'チンポ根元', 'チンポ根元+', 'チンポサオ', 'チンポサオ+', 'チンポ亀頭', 'チンポ亀頭+',
        'チ○コ1', 'チ○コ2', 'チ○コ3', 'チ○コ4',
    }
    for cands in (*ARM_IK_CANDIDATES.values(), *ELBOW_IK_CANDIDATES.values()):
        core_names.update(_norm_name(c) for c in cands)
    keep = set()
    stack = [skel.by_name[n] for n in core_names if n in skel.by_name]
    stack.extend(skel.leg_ik_bone_indices.values())
    stack.extend(skel.toe_ik_bone_indices.values())
    stack.extend(skel.arm_ik_bone_indices.values())
    if skel.pelvis_ik_bone_idx is not None:
        stack.append(skel.pelvis_ik_bone_idx)
    while stack:
        idx = stack.pop()
        if idx in keep or idx < 0 or idx >= len(skel.bones):
            continue
        keep.add(idx)
        b = skel.bones[idx]
        if 0 <= b.parent < len(skel.bones):
            stack.append(b.parent)
        if b.inherit_parent is not None and 0 <= b.inherit_parent < len(skel.bones):
            stack.append(b.inherit_parent)
        if b.ik_target is not None and 0 <= b.ik_target < len(skel.bones):
            stack.append(b.ik_target)
        for li in b.ik_links:
            if 0 <= li < len(skel.bones):
                stack.append(li)

    # Sort by EXACT MMD PMX 2.0/2.1 deformation order: (after_physics, deform_layer, index)
    ordered = sorted(keep, key=lambda i: (bool(skel.bones[i].flags & 0x1000), skel.bones[i].deform_layer, i))
    skel.eval_indices = tuple(ordered)

    # Precompute children & grant-children maps inside eval_indices for fast subtree updates
    ch_tmp: dict[int, list[int]] = {}
    gr_tmp: dict[int, list[int]] = {}
    for i in ordered:
        b = skel.bones[i]
        if b.parent in keep:
            ch_tmp.setdefault(b.parent, []).append(i)
        if b.inherit_parent in keep and (b.inherit_rot or b.inherit_pos) and abs(b.inherit_rate) > 1e-7:
            gr_tmp.setdefault(b.inherit_parent, []).append(i)
    skel.children_map = {k: tuple(v) for k, v in ch_tmp.items()}
    skel.grant_children_map = {k: tuple(v) for k, v in gr_tmp.items()}
    _compute_pmx_segment_radii(skel, sampled_verts)


def _compute_pmx_segment_radii(skel: PmxSkeleton, sampled_verts: dict[int, list[Vector]] | None) -> None:
    """Measure per-segment anatomical cross-section ellipsoids (r_side, r_front, r_back) in PMX units,
    combining skeleton-proportional defaults with actual mesh vertex measurements (clamped against loose cloth)."""
    sh = max(1.6, skel.shoulder_width)
    hw = max(1.2, skel.hip_width)
    # Proportion-derived anatomical defaults in PMX units (exact match to measured Izumi/Maran/MaleBase/Haku!)
    defaults: dict[str, tuple[float, float, float]] = {
        'pelvis':    (hw * 0.66, hw * 0.56, hw * 0.62),
        'waist':     (sh * 0.36, sh * 0.33, sh * 0.28),
        'chest':     (sh * 0.44, sh * 0.37, sh * 0.35),
        'head':      (sh * 0.32, sh * 0.38, sh * 0.34),
        'l_thigh':   (hw * 0.40, hw * 0.42, hw * 0.42),
        'r_thigh':   (hw * 0.40, hw * 0.42, hw * 0.42),
        'l_calf':    (hw * 0.26, hw * 0.24, hw * 0.31),
        'r_calf':    (hw * 0.26, hw * 0.24, hw * 0.31),
        'l_uparm':   (sh * 0.16, sh * 0.16, sh * 0.16),
        'r_uparm':   (sh * 0.16, sh * 0.16, sh * 0.16),
        'l_forearm': (sh * 0.13, sh * 0.13, sh * 0.13),
        'r_forearm': (sh * 0.13, sh * 0.13, sh * 0.13),
        'dick':      (0.30, 0.30, 0.30),
    }
    radii = dict(defaults)
    if sampled_verts:
        seg_defs = (
            ('pelvis',    '下半身', '上半身', ('下半身', '腰'), False, -0.5, 0.85),
            ('waist',     '上半身', '上半身2', ('上半身',), False, 0.15, 0.85),
            ('chest',     '上半身2', '首', ('上半身2', '上半身3', '胸', '左胸', '右胸', '左肩', '右肩'), False, 0.10, 0.88),
            ('head',      '頭', None, ('頭',), False, -0.05, 1.25),
            ('l_thigh',   '左足', '左ひざ', ('左足', '左足D'), False, 0.15, 0.85),
            ('r_thigh',   '右足', '右ひざ', ('右足', '右足D'), False, 0.15, 0.85),
            ('l_calf',    '左ひざ', '左足首', ('左ひざ', '左ひざD'), False, 0.15, 0.85),
            ('r_calf',    '右ひざ', '右足首', ('右ひざ', '右ひざD'), False, 0.15, 0.85),
            ('l_uparm',   '左腕', '左ひじ', ('左腕', '左腕捩'), True, 0.15, 0.85),
            ('r_uparm',   '右腕', '右ひじ', ('右腕', '右腕捩'), True, 0.15, 0.85),
            ('l_forearm', '左ひじ', '左手首', ('左ひじ', '左手捩'), True, 0.15, 0.85),
            ('r_forearm', '右ひじ', '右手首', ('右ひじ', '右手捩'), True, 0.15, 0.85),
        )
        def _pct(arr: list[float], q: float, fb: float) -> float:
            if len(arr) < 8:
                return fb
            arr.sort()
            return arr[min(len(arr) - 1, int(len(arr) * q))]

        measured_ok: set[str] = set()
        l_hip_p, r_hip_p = skel.pos('左足'), skel.pos('右足')
        hip_mid_p = ((l_hip_p + r_hip_p) * 0.5) if (l_hip_p is not None and r_hip_p is not None) else None
        for sname, ba, bb, bnames, is_arm, t0, t1 in seg_defs:
            if sname == 'pelvis' and hip_mid_p is not None:
                pA = hip_mid_p
                pB = skel.pos('下半身') or skel.pos('上半身')
            else:
                pA = skel.pos(ba)
                pB = skel.pos(bb) if bb else (pA + Vector((0.0, 0.0, 2.0)) if pA is not None else None)
            if pA is None or pB is None:
                continue
            axis = pB - pA
            L = axis.length
            if L < 1e-4:
                continue
            u = axis / L
            pts = []
            for bn in bnames:
                idx = skel.by_name.get(_norm_name(bn))
                if idx is not None and idx in sampled_verts:
                    pts.extend(sampled_verts[idx])
            if len(pts) < 20:
                continue
            d_side, d_front, d_back = defaults[sname]
            cap_r = max(d_side, d_front, d_back) * 2.2
            rx_vals, yf_vals, yb_vals = [], [], []
            for pt in pts:
                dv = pt - pA
                t = dv.dot(u) / L
                if t < t0 or t > t1:
                    continue
                perp = pt - (pA + u * (t * L))
                if perp.length > cap_r:
                    continue
                rx_vals.append(abs(perp.z) if is_arm else abs(perp.x))
                fy = -perp.y
                if fy >= 0.0:
                    yf_vals.append(fy)
                else:
                    yb_vals.append(-fy)
            if len(rx_vals) >= 16:
                rs = max(d_side * 0.60, min(d_side * 1.45, _pct(rx_vals, 0.80, d_side)))
                rf = max(d_front * 0.60, min(d_front * 1.45, _pct(yf_vals, 0.80, d_front)))
                rb = max(d_back * 0.60, min(d_back * 1.45, _pct(yb_vals, 0.80, d_back)))
                radii[sname] = (rs, rf, rb)
                measured_ok.add(sname)
        # Symmetrize L/R limb pairs if only one side had enough vertices
        for base in ('thigh', 'calf', 'uparm', 'forearm'):
            lk, rk = 'l_' + base, 'r_' + base
            if lk in measured_ok and rk not in measured_ok:
                radii[rk] = radii[lk]
            elif rk in measured_ok and lk not in measured_ok:
                radii[lk] = radii[rk]
    skel.segment_radii = radii


def detect_arm_ik_tracks(motion) -> dict[str, str]:
    """Return {'L': raw_bone_name, 'R': raw_bone_name} for any animated Arm/Hand IK track in motion."""
    norm_to_raw = {_norm_name(k): k for k in motion.bones.keys()}
    norm_ik = {_norm_name(k): v for k, v in motion.ik.items()}
    found = {}
    for side in ('L', 'R'):
        for cand in ARM_IK_CANDIDATES[side]:
            norm = _norm_name(cand)
            raw = norm_to_raw.get(norm)
            if raw is None:
                continue
            tog = norm_ik.get(norm)
            if tog and not any(tog.values):
                continue
            tr = motion.bones[raw]
            if any(abs(v) > 1e-4 for p, _r, _ in tr.values for v in p):
                found[side] = raw
                break
    return found


def _motion_has_translation(track) -> bool:
    for p, _r, _ in track.values:
        if abs(p[0]) > 1e-6 or abs(p[1]) > 1e-6 or abs(p[2]) > 1e-6:
            return True
    return False


def prepare_pmx_motion_context(skel: PmxSkeleton, motion) -> dict:
    """Precompute per-(skel, motion) track lookup, Arm-IK aliases, and EAI `activeGoal` flags."""
    bones = skel.bones
    arm_iks = detect_arm_ik_tracks(motion)
    # Map PMX bone index -> VMD Track (with Arm IK name aliasing when VMD & PMX use synonyms)
    track_for_idx: dict[int, object] = {}
    ik_toggle_for_idx: dict[int, object] = {}
    for i in skel.eval_indices:
        nm = bones[i].name
        tr = motion.bones.get(nm)
        if tr is not None:
            track_for_idx[i] = tr
        tog = motion.ik.get(nm)
        if tog is not None:
            ik_toggle_for_idx[i] = tog
    for side_en, raw_name in arm_iks.items():
        pmx_ik_idx = skel.arm_ik_bone_indices.get(side_en)
        if pmx_ik_idx is not None and pmx_ik_idx not in track_for_idx:
            track_for_idx[pmx_ik_idx] = motion.bones[raw_name]
            norm_raw = _norm_name(raw_name)
            if norm_raw in motion.ik and pmx_ik_idx not in ik_toggle_for_idx:
                ik_toggle_for_idx[pmx_ik_idx] = motion.ik[norm_raw]

    has_vbase = ('全ての親' in motion.bones and '全ての親' not in skel.by_name)
    vbase_has_trans = _motion_has_translation(motion.bones['全ての親']) if has_vbase else False

    def ancestor_has_keys(idx: int) -> bool:
        cur = idx
        visited = set()
        while 0 <= cur < len(bones) and cur not in visited:
            visited.add(cur)
            if cur in track_for_idx:
                return True
            cur = bones[cur].parent
        return has_vbase

    def chain_has_translation(idx: int) -> bool:
        cur = idx
        visited = set()
        while 0 <= cur < len(bones) and cur not in visited:
            visited.add(cur)
            tr = track_for_idx.get(cur)
            if tr is not None and _motion_has_translation(tr):
                return True
            cur = bones[cur].parent
        return vbase_has_trans

    # Precompute activeGoal (exact EAI native_vmd.h:242 rule) for Leg, Toe, Arm, and Pelvis Soft-Body IK bones
    leg_ik_set = set(skel.leg_ik_bone_indices.values())
    toe_ik_set = set(skel.toe_ik_bone_indices.values())
    arm_ik_set = set(skel.arm_ik_bone_indices.values())
    active_ik_goal: dict[int, str] = {}
    for ik_idx in (*leg_ik_set, *toe_ik_set, *arm_ik_set):
        b = bones[ik_idx]
        if b.ik_target is None or not b.ik_link_specs:
            continue
        if ik_idx in leg_ik_set:
            hip_idx = b.ik_link_specs[1].bone_idx if len(b.ik_link_specs) >= 2 else b.ik_link_specs[0].bone_idx
            if ancestor_has_keys(ik_idx) or chain_has_translation(hip_idx):
                active_ik_goal[ik_idx] = 'leg'
        elif ik_idx in toe_ik_set:
            ank_idx = b.ik_link_specs[0].bone_idx
            if ancestor_has_keys(ik_idx) or chain_has_translation(ank_idx):
                active_ik_goal[ik_idx] = 'toe'
        elif ik_idx in arm_ik_set:
            # ONLY activate PMX Arm IK when the Arm IK bone ITSELF has real non-zero VMD translation
            # (or an explicit IK toggle ON with a dedicated non-root parent controller translating)
            # and is not permanently toggled OFF in motion.ik! Never trigger Arm IK on FK-animated
            # scenes whose VMD omits Arm IK or only carries a rest-pose (0,0,0) keyframe.
            tr_a = track_for_idx.get(ik_idx)
            tog_a = ik_toggle_for_idx.get(ik_idx)
            has_own_trans = (tr_a is not None and _motion_has_translation(tr_a))
            has_parent_ctrl = False
            if not has_own_trans and tog_a is not None and any(tog_a.values):
                cur_p = b.parent
                seen_p = set()
                while 0 <= cur_p < len(bones) and cur_p not in seen_p:
                    seen_p.add(cur_p)
                    if bones[cur_p].name in ('全ての親', 'センター', 'グルーブ', '腰'):
                        break
                    tr_p_anc = track_for_idx.get(cur_p)
                    if tr_p_anc is not None and _motion_has_translation(tr_p_anc):
                        has_parent_ctrl = True
                        break
                    cur_p = bones[cur_p].parent
            if (has_own_trans or has_parent_ctrl) and (tog_a is None or any(tog_a.values)):
                active_ik_goal[ik_idx] = 'arm'

    if skel.pelvis_ik_bone_idx is not None:
        pik = skel.pelvis_ik_bone_idx
        tr_p = track_for_idx.get(pik)
        if tr_p is not None and _motion_has_translation(tr_p):
            active_ik_goal[pik] = 'pelvis_soft'

    # Synthesize virtual Arm IK (in `全ての親` space, matching SinSack_1822 / Maran IK Arms) when
    # a VMD drives `左腕IK`/`右腕IK` on a PMX like `Maran.pmx` that omits explicit arm IK bones.
    virtual_arm_ik: list[dict] = []
    for side_en, raw_name in arm_iks.items():
        if side_en in skel.arm_ik_bone_indices:
            continue
        side_jp = '左' if side_en == 'L' else '右'
        ua_i = skel.by_name.get(side_jp + '腕')
        el_i = skel.by_name.get(side_jp + 'ひじ')
        wr_i = skel.by_name.get(side_jp + '手首')
        if ua_i is None or el_i is None or wr_i is None:
            continue
        rp_i = skel.by_name.get('全ての親')
        vbone = PmxBone(
            index=-1, name=raw_name, en=raw_name,
            pos=bones[wr_i].pos.copy(),
            parent=rp_i if rp_i is not None else -1,
            flags=0x0020, inherit_rot=False, inherit_pos=False, inherit_parent=None, inherit_rate=0.0,
            ik_target=wr_i, ik_loops=24, ik_limit_angle=0.8,
            ik_links=(el_i, ua_i),
            ik_link_specs=(PmxIkLink(el_i, False), PmxIkLink(ua_i, False)),
        )
        norm_raw = _norm_name(raw_name)
        virtual_arm_ik.append({
            'side': side_en,
            'track': motion.bones[raw_name],
            'toggle': motion.ik.get(norm_raw),
            'bone': vbone,
            'root_parent_idx': rp_i,
        })

    # Detect legacy PMD double-180deg root trap (e.g. `正常な組み体操サブ(肉男用).vmd`):
    # On old PMD models where `センター`/`左足IK`/`右足IK` were NOT children of `全ての親`,
    # all four carry ~180deg Z rotation. Applying `全ての親` as their parent on a modern PMX
    # double-rotates 180+180=360deg and turns the actor 180deg backwards away from their partner!
    rp_idx = skel.by_name.get('全ての親')
    if rp_idx is not None and rp_idx in track_for_idx:
        if all(k in motion.bones for k in ('全ての親', 'センター', '左足IK', '右足IK')):
            def _lin0(_i, _a, p):
                return p
            q_rp = _sample_vmd_track(motion.bones['全ての親'], 0.0, _lin0, False)[1]
            q_ct = _sample_vmd_track(motion.bones['センター'], 0.0, _lin0, False)[1]
            q_li = _sample_vmd_track(motion.bones['左足IK'], 0.0, _lin0, False)[1]
            q_ri = _sample_vmd_track(motion.bones['右足IK'], 0.0, _lin0, False)[1]
            if (abs(q_rp.z) > 0.96 and abs(q_ct.z) > 0.96
                    and abs(q_li.z) > 0.96 and abs(q_ri.z) > 0.96):
                del track_for_idx[rp_idx]

    # Precompute active missing virtual-track fold rules ONCE per (skel, motion) instead of 33 checks/frame!
    # Tuple: (virtual_name, target_name, before, invert, has_tr, rot_tr_by_target, post_ik)
    _FOLD_SPECS = [
        ('グルーブ', 'センター', False, False, True, True, False),
        ('グルーブ+', 'センター', False, False, True, True, False),
        ('腰', '下半身', True, False, True, False, False),
        ('腰', '上半身', True, False, False, False, False),
        ('腰', '左足', True, True, False, False, False),
        ('腰', '右足', True, True, False, False, False),
        ('上半身1', '上半身2', True, False, False, False, False),
        ('上半身1.5', '上半身2', True, False, False, False, False),
        ('上半身3', '上半身2', False, False, False, False, False),
        ('チンポ根元', 'Dick_01', False, False, False, False, False),
        ('チンポ根元+', 'Dick_01', False, False, False, False, False),
        ('チンポサオ', 'Dick_03', False, False, False, False, False),
        ('チンポサオ+', 'Dick_03', False, False, False, False, False),
        ('チンポ亀頭', 'Dick_06', False, False, False, False, False),
        ('チンポ亀頭+', 'Dick_06', False, False, False, False, False),
    ]
    for _sjp in ('左', '右'):
        _FOLD_SPECS.extend((
            (_sjp + '肩P', _sjp + '肩', True, False, False, False, False),
            (_sjp + '肩P+', _sjp + '肩', True, False, False, False, False),
            (_sjp + '肩P', _sjp + '腕', True, True, False, False, False),
            (_sjp + '肩P+', _sjp + '腕', True, True, False, False, False),
            (_sjp + '腕+', _sjp + '腕', True, False, False, False, False),
            (_sjp + 'ひじ+', _sjp + 'ひじ', False, False, False, False, False),
            (_sjp + '手首+', _sjp + '手首', False, False, False, False, False),
            # D-bones are post-IK deformation bones in MMD: fold AFTER Leg/Toe IK so IK never wipes them out!
            (_sjp + '足D', _sjp + '足', False, False, False, False, True),
            (_sjp + 'ひざD', _sjp + 'ひざ', False, False, False, False, True),
            (_sjp + '足首D', _sjp + '足首', False, False, False, False, True),
        ))
    active_eval_set = set(skel.eval_indices)
    fold_rules = []
    post_ik_fold_rules = []
    for vn, tn, bef, inv, has_tr, rot_tr, post_ik in _FOLD_SPECS:
        if vn in motion.bones and vn not in skel.by_name:
            ti = skel.by_name.get(tn)
            if ti is not None and ti in active_eval_set:
                item = (motion.bones[vn], ti, bef, inv, has_tr, rot_tr)
                if post_ik:
                    post_ik_fold_rules.append(item)
                else:
                    fold_rules.append(item)

    # Precompute per-track translation flags & CCD link chains ONCE per (skel, motion)
    track_has_pos = {i: _motion_has_translation(tr) for i, tr in track_for_idx.items()}
    ccd_chains_cache: dict[int, list] = {}
    def _build_ccd_chains(ik_b: PmxBone):
        eff_i = ik_b.ik_target
        if eff_i is None or not ik_b.ik_link_specs:
            return []
        res = []
        for spec in ik_b.ik_link_specs:
            path = []
            cur = eff_i
            seen = set()
            while cur >= 0 and cur not in seen:
                seen.add(cur)
                path.append(cur)
                if cur == spec.bone_idx:
                    path.reverse()
                    res.append((spec, tuple(path)))
                    break
                cur = bones[cur].parent
        return res
    for ik_i, ik_kind in active_ik_goal.items():
        if ik_kind in ('arm', 'pelvis_soft'):
            ccd_chains_cache[ik_i] = _build_ccd_chains(bones[ik_i])
    for v_item in virtual_arm_ik:
        v_item['link_chains'] = _build_ccd_chains(v_item['bone'])

    rel_rest = {
        i: (bones[i].pos - bones[bones[i].parent].pos)
        for i in skel.eval_indices
        if 0 <= bones[i].parent < len(bones)
    }

    ctx = {
        'track_for_idx': track_for_idx,
        'track_has_pos': track_has_pos,
        'ik_toggle_for_idx': ik_toggle_for_idx,
        'active_ik_goal': active_ik_goal,
        'has_vbase': has_vbase,
        'virtual_arm_ik': virtual_arm_ik,
        'fold_rules': fold_rules,
        'post_ik_fold_rules': post_ik_fold_rules,
        'ccd_chains_cache': ccd_chains_cache,
        'rel_rest': rel_rest,
    }

    return ctx


def _solve_pmx_ccd_ik(skel: PmxSkeleton, ik_bone: PmxBone, goal: Vector,
                      eff_pos: dict[int, Vector], eff_rot: dict[int, Quaternion],
                      world_pos: dict[int, Vector], world_rot: dict[int, Quaternion],
                      update_bone_fn, precomp_chains=None) -> bool:
    """Official MMD PMX 2.0/2.1 CCD IK solver honoring PMX `ik_loops`, `ik_limit_angle`, and link angle limits."""
    bones = skel.bones
    eff_i = ik_bone.ik_target
    if eff_i is None or not ik_bone.ik_link_specs:
        return False
    loops = max(1, min(int(ik_bone.ik_loops or 20), 100))
    unit_limit = max(0.005, min(float(ik_bone.ik_limit_angle or 1.0), math.pi))

    if precomp_chains is not None:
        link_chains = precomp_chains
    else:
        def chain_to_eff(link_i: int) -> list[int]:
            path = []
            cur = eff_i
            seen = set()
            while cur >= 0 and cur not in seen:
                seen.add(cur)
                path.append(cur)
                if cur == link_i:
                    path.reverse()
                    return path
                cur = bones[cur].parent
            return []
        link_chains = [(spec, chain_to_eff(spec.bone_idx)) for spec in ik_bone.ik_link_specs]
        link_chains = [(spec, ch) for spec, ch in link_chains if ch]
    if not link_chains:
        return False

    changed = False
    prev_d2 = float('inf')
    stagnant = 0
    for it_ccd in range(loops):
        cur_d2 = (goal - world_pos[eff_i]).length_squared
        if cur_d2 < 1e-8:
            break
        if it_ccd >= 4 and prev_d2 - cur_d2 < 1e-10 * max(1.0, cur_d2):
            stagnant += 1
            if stagnant >= 2:
                break
        else:
            stagnant = 0
        prev_d2 = cur_d2
        iter_changed = False
        for spec, ch in link_chains:
            li = spec.bone_idx
            l_pos = world_pos[li]
            l_inv = world_rot[li].conjugated()
            v_eff = l_inv @ (world_pos[eff_i] - l_pos)
            v_tgt = l_inv @ (goal - l_pos)
            if v_eff.length_squared < 1e-10 or v_tgt.length_squared < 1e-10:
                continue
            v_eff.normalize()
            v_tgt.normalize()
            dot = max(-1.0, min(1.0, v_eff.dot(v_tgt)))
            angle = math.acos(dot)
            if angle < 1e-5:
                continue
            axis = v_eff.cross(v_tgt)
            if axis.length_squared < 1e-10:
                continue
            axis.normalize()
            step = min(angle, unit_limit)
            dq = Quaternion(axis, step)
            new_local = (eff_rot[li] @ dq).normalized()
            if spec.has_limit:
                eul = new_local.to_euler('XYZ')
                mn, mx = spec.limit_min, spec.limit_max
                cx = max(mn[0], min(mx[0], eul.x))
                cy = max(mn[1], min(mx[1], eul.y))
                cz = max(mn[2], min(mx[2], eul.z))
                new_local = Euler((cx, cy, cz), 'XYZ').to_quaternion().normalized()
            eff_rot[li] = new_local
            for ci in ch:
                update_bone_fn(ci)
            changed = True
            iter_changed = True
        if not iter_changed:
            break
    return changed


def eval_pmx_pose(skel: PmxSkeleton, motion, frame: float, bezier,
                  bake_leg_ik: bool = True, bake_arm_ik: bool = True,
                  motion_ctx: dict | None = None) -> dict[str, tuple[Vector, Quaternion]]:
    """Evaluate TRUE source MMD PMX pose at `frame` in Blender Z-up PMX units.

    Strictly follows MMD PMX 2.0/2.1 `(after_physics, deform_layer, bone_index)` order
    with `EndfieldAnimationImporter`'s exact `SolveVmdLeg` + `SolveVmdToe` + PMX CCD Arm IK
    and post-IK `付与親` grant-parent inheritance.

    Returns dict[bone_name -> (world_pos: Vector, world_rot: Quaternion)].
    """
    if motion_ctx is None:
        motion_ctx = prepare_pmx_motion_context(skel, motion)

    bones = skel.bones
    active_indices = skel.eval_indices
    track_for_idx = motion_ctx['track_for_idx']
    track_has_pos = motion_ctx.get('track_has_pos')
    ik_toggle_for_idx = motion_ctx['ik_toggle_for_idx']
    active_ik_goal = motion_ctx['active_ik_goal']
    has_vbase = motion_ctx['has_vbase']
    fold_rules = motion_ctx.get('fold_rules', ())
    ccd_chains_cache = motion_ctx.get('ccd_chains_cache', {})
    rel_rest_map = motion_ctx.get('rel_rest')

    zero_v = _ZERO_V
    ident_q = _IDENT_Q

    local_pos: dict[int, Vector] = {}
    local_rot: dict[int, Quaternion] = {}
    for i in active_indices:
        tr = track_for_idx.get(i)
        if tr is not None:
            want_pos = track_has_pos.get(i, True) if track_has_pos is not None else True
            p, q = _sample_vmd_track(tr, frame, bezier, want_pos)
            local_pos[i] = p
            local_rot[i] = q
        else:
            local_pos[i] = zero_v
            local_rot[i] = ident_q

    vbase_p, vbase_q = zero_v, ident_q
    if has_vbase:
        vbase_p, vbase_q = _sample_vmd_track(motion.bones['全ての親'], frame, bezier, True)

    # Fold ONLY active missing virtual VMD tracks precomputed in motion_ctx
    for v_tr, ti, before, invert, has_tr, rot_tr in fold_rules:
        vp, vq = _sample_vmd_track(v_tr, frame, bezier, has_tr)
        if invert:
            vq = vq.inverted()
        if has_tr and vp is not None:
            local_pos[ti] = local_pos[ti] + (local_rot[ti] @ vp if rot_tr else vp)
        local_rot[ti] = (vq @ local_rot[ti]).normalized() if before else (local_rot[ti] @ vq).normalized()

    eff_pos: dict[int, Vector] = {}
    eff_rot: dict[int, Quaternion] = {}
    ik_rot: dict[int, Quaternion] = {}
    world_pos: dict[int, Vector] = {}
    world_rot: dict[int, Quaternion] = {}

    def apply_grant(i: int):
        b = bones[i]
        p = local_pos[i]
        r = (local_rot[i] @ ik_rot[i]).normalized() if i in ik_rot else local_rot[i]
        ip = b.inherit_parent
        rate = b.inherit_rate
        if ip is not None and ip in eff_rot and abs(rate) > 1e-7:
            use_local = bool(b.flags & 0x0080)
            src_r = local_rot[ip] if (use_local and ip in local_rot) else eff_rot[ip]
            src_p = local_pos[ip] if (use_local and ip in local_pos) else eff_pos[ip]
            if b.inherit_rot:
                abs_r = abs(rate)
                if abs_r <= 1.0:
                    add_r = ident_q.slerp(src_r if rate >= 0.0 else src_r.inverted(), abs_r)
                else:
                    q_u = src_r if src_r.w >= 0.0 else -src_r
                    ang = q_u.angle
                    add_r = Quaternion(q_u.axis, ang * rate).normalized() if ang > 1e-6 else ident_q
                r = (r @ add_r).normalized()
            if b.inherit_pos:
                p = p + src_p * rate
        eff_pos[i] = p
        eff_rot[i] = r

    def update_world_one(i: int):
        b = bones[i]
        p_idx = b.parent
        if p_idx not in world_pos:
            if has_vbase:
                world_rot[i] = (vbase_q @ eff_rot[i]).normalized()
                world_pos[i] = vbase_p + vbase_q @ (b.pos + eff_pos[i])
            else:
                world_rot[i] = eff_rot[i]
                world_pos[i] = b.pos + eff_pos[i]
        else:
            rel_rest = rel_rest_map[i] if (rel_rest_map is not None and i in rel_rest_map) else (b.pos - bones[p_idx].pos)
            world_pos[i] = world_pos[p_idx] + world_rot[p_idx] @ (rel_rest + eff_pos[i])
            world_rot[i] = (world_rot[p_idx] @ eff_rot[i]).normalized()

    def propagate_from(roots: tuple[int, ...]):
        # Update world transforms & any already-evaluated grant children in BFS/deform order
        dirty = set(roots)
        queue = list(roots)
        qi = 0
        while qi < len(queue):
            u = queue[qi]
            qi += 1
            if u in world_pos:
                update_world_one(u)
            for c in skel.children_map.get(u, ()):
                if c in world_pos and c not in dirty:
                    dirty.add(c)
                    queue.append(c)
            for gc in skel.grant_children_map.get(u, ()):
                if gc in world_pos:
                    apply_grant(gc)
                    update_world_one(gc)
                    if gc not in dirty:
                        dirty.add(gc)
                        queue.append(gc)

    def ensure_evaluated(i: int):
        if i in world_pos:
            return
        b = bones[i]
        if b.parent in local_rot and b.parent not in world_pos:
            ensure_evaluated(b.parent)
        if b.inherit_parent is not None and b.inherit_parent in local_rot and b.inherit_parent not in eff_rot:
            ensure_evaluated(b.inherit_parent)
        apply_grant(i)
        update_world_one(i)

    # Walk active_indices in EXACT MMD (after_physics, deform_layer, bone_index) order!
    leg_ik_pos_for_ank: dict[int, Vector] = {}
    leg_ik_rot_for_ank: dict[int, Quaternion] = {}
    for i in active_indices:
        ensure_evaluated(i)
        ik_kind = active_ik_goal.get(i)
        if ik_kind is None:
            continue
        tog = ik_toggle_for_idx.get(i)
        if tog is not None and not tog.enabled(frame):
            continue
        b = bones[i]
        if ik_kind == 'leg' and bake_leg_ik:
            if len(b.ik_link_specs) >= 2 and b.ik_target is not None:
                kn_spec = b.ik_link_specs[0]
                hip_spec = b.ik_link_specs[1]
                kn_i, hip_i, end_i = kn_spec.bone_idx, hip_spec.bone_idx, b.ik_target
                ensure_evaluated(hip_i)
                ensure_evaluated(kn_i)
                ensure_evaluated(end_i)
                par_i = bones[hip_i].parent
                par_q = world_rot[par_i] if par_i in world_rot else (vbase_q if has_vbase else ident_q)
                goal_local = par_q.inverted() @ (world_pos[i] - world_pos[hip_i])
                upper = bones[kn_i].pos - bones[hip_i].pos
                lower = bones[end_i].pos - bones[kn_i].pos
                min_flex = max(0.0, kn_spec.limit_min[0]) if kn_spec.has_limit else 0.0
                max_flex = min(math.pi, kn_spec.limit_max[0]) if kn_spec.has_limit and kn_spec.limit_max[0] > 0.05 else math.pi
                new_hip, new_knee = solve_vmd_leg_eai(upper, lower, goal_local, eff_rot[hip_i], eff_rot[kn_i], min_flex, max_flex)
                ik_rot[hip_i] = (local_rot[hip_i].inverted() @ new_hip).normalized()
                ik_rot[kn_i] = (local_rot[kn_i].inverted() @ new_knee).normalized()
                eff_rot[hip_i] = new_hip
                eff_rot[kn_i] = new_knee
                propagate_from((hip_i, kn_i))
                leg_ik_pos_for_ank[end_i] = world_pos[i].copy()
                leg_ik_rot_for_ank[end_i] = world_rot[i].copy()
        elif ik_kind == 'toe' and bake_leg_ik:
            if b.ik_link_specs and b.ik_target is not None:
                ank_i = b.ik_link_specs[0].bone_idx
                end_i = b.ik_target
                ensure_evaluated(ank_i)
                ensure_evaluated(end_i)
                par_i = bones[ank_i].parent
                par_q = world_rot[par_i] if par_i in world_rot else (vbase_q if has_vbase else ident_q)
                # Smooth C1 overstretch blend (eliminates binary >0.15 PMX-unit 39-70deg ankle pop!)
                leg_ref = leg_ik_pos_for_ank.get(ank_i)
                if leg_ref is not None:
                    ov = (world_pos[ank_i] - leg_ref).length
                    if ov > 0.08:
                        u_ov = min(1.0, (ov - 0.08) / 0.32)
                        w_ov = u_ov * u_ov * (3.0 - 2.0 * u_ov)
                        ref_o = world_pos[ank_i].lerp(leg_ref, w_ov)
                        goal_vec_w = world_pos[i] - ref_o
                    else:
                        goal_vec_w = world_pos[i] - world_pos[ank_i]
                else:
                    goal_vec_w = world_pos[i] - world_pos[ank_i]
                goal_local = par_q.inverted() @ goal_vec_w
                tail = bones[end_i].pos - bones[ank_i].pos
                solved_ank = solve_vmd_toe_eai(tail, goal_local, eff_rot[ank_i])
                ik_rot[ank_i] = (local_rot[ank_i].inverted() @ solved_ank).normalized()
                eff_rot[ank_i] = solved_ank
                propagate_from((ank_i,))
        elif ik_kind == 'arm' and bake_arm_ik:
            for spec in b.ik_link_specs:
                ensure_evaluated(spec.bone_idx)
            if b.ik_target is not None:
                ensure_evaluated(b.ik_target)
            if _solve_pmx_ccd_ik(skel, b, world_pos[i], eff_pos, eff_rot, world_pos, world_rot, update_world_one, precomp_chains=ccd_chains_cache.get(i)):
                propagate_from(tuple(spec.bone_idx for spec in reversed(b.ik_link_specs)))
        elif ik_kind == 'pelvis_soft':
            # Exact 1-bone LookAt for `チンポIK` driving `Dick Auto` (parent of Dick_01..Dick_08)
            if b.ik_link_specs and b.ik_target is not None:
                da_i = b.ik_link_specs[0].bone_idx
                end_i = b.ik_target
                ensure_evaluated(da_i)
                ensure_evaluated(end_i)
                cur_v = world_pos[end_i] - world_pos[da_i]
                tgt_v = world_pos[i] - world_pos[da_i]
                if cur_v.length_squared > 1e-8 and tgt_v.length_squared > 1e-8:
                    q_w_delta = cur_v.normalized().rotation_difference(tgt_v.normalized())
                    max_rad = math.radians(48.0)
                    if q_w_delta.angle > max_rad and q_w_delta.angle > 1e-5:
                        q_w_delta = Quaternion(q_w_delta.axis, max_rad)
                    w_inv = world_rot[da_i].inverted()
                    dq_loc = (w_inv @ q_w_delta @ world_rot[da_i]).normalized()
                    eff_rot[da_i] = (eff_rot[da_i] @ dq_loc).normalized()
                    propagate_from((da_i,))

    # Solve synthesized virtual Arm IK (e.g. Maran VMDs with `左腕IK`/`右腕IK` on `Maran.pmx`)
    if bake_arm_ik and motion_ctx.get('virtual_arm_ik'):
        for vaik in motion_ctx['virtual_arm_ik']:
            tog = vaik['toggle']
            if tog is not None and not tog.enabled(frame):
                continue
            vb = vaik['bone']
            for spec in vb.ik_link_specs:
                ensure_evaluated(spec.bone_idx)
            ensure_evaluated(vb.ik_target)
            vp, _vq = _sample_vmd_track(vaik['track'], frame, bezier, True)
            if vp is None:
                vp = zero_v
            rpi = vaik['root_parent_idx']
            if rpi is not None and rpi in world_pos:
                goal_w = world_pos[rpi] + world_rot[rpi] @ ((vb.pos - bones[rpi].pos) + vp)
            elif has_vbase:
                goal_w = vbase_p + vbase_q @ (vb.pos + vp)
            else:
                goal_w = vb.pos + vp
            if _solve_pmx_ccd_ik(skel, vb, goal_w, eff_pos, eff_rot, world_pos, world_rot, update_world_one, precomp_chains=vaik.get('link_chains')):
                propagate_from(tuple(spec.bone_idx for spec in reversed(vb.ik_link_specs)))

    # Apply post-IK virtual D-bone folds (足D/ひざD/足首D) AFTER Leg/Toe IK so IK never wipes them out!
    post_ik_rules = motion_ctx.get('post_ik_fold_rules', ())
    if post_ik_rules:
        dirty_post = []
        for v_tr, ti, before, invert, has_tr, _rot_tr in post_ik_rules:
            ensure_evaluated(ti)
            _vp, vq = _sample_vmd_track(v_tr, frame, bezier, False)
            if invert:
                vq = vq.inverted()
            if abs(1.0 - abs(vq.w)) > 1e-6:
                eff_rot[ti] = (vq @ eff_rot[ti]).normalized() if before else (eff_rot[ti] @ vq).normalized()
                dirty_post.append(ti)
        if dirty_post:
            propagate_from(tuple(dirty_post))

    out = {}
    for i in active_indices:
        b = bones[i]
        if b.name and b.name not in out:
            out[b.name] = (world_pos[i], world_rot[i])
    return out


class SourceSkeletonLibrary:
    """Auto-indexes MMD reference PMX skeletons from caller-supplied roots and matches VMD headers."""

    DEFAULT_PATHS: dict[str, str] = {}

    def __init__(self, extra_roots: tuple[str, ...] = (), known_paths: dict[str, str] | None = None):
        self._cache: dict[str, PmxSkeleton] = {}
        self._key_paths: dict[str, str] = {}
        self._model_paths: dict[str, set[str]] = {}
        for k, path in (known_paths if known_paths is not None else self.DEFAULT_PATHS).items():
            if os.path.isfile(path):
                self._key_paths[k] = path
        for root in extra_roots:
            if not os.path.isdir(root):
                continue
            for r, _ds, fs in os.walk(root):
                for f in fs:
                    fl = f.lower()
                    if not fl.endswith('.pmx'):
                        continue
                    full = os.path.join(r, f)
                    try:
                        with open(full, 'rb') as stream:
                            header = stream.read(9)
                            if len(header) != 9 or header[:4] != b'PMX ':
                                continue
                            globals_ = stream.read(header[8])
                            if len(globals_) < 8:
                                continue
                            encoding = 'utf-16-le' if globals_[0] == 0 else 'utf-8'
                            for _ in range(2):
                                size_data = stream.read(4)
                                if len(size_data) != 4:
                                    break
                                size, = struct.unpack('<i', size_data)
                                if not 0 <= size <= 1048576:
                                    break
                                name = stream.read(size).decode(encoding)
                                for alias in (name, name.encode('cp932', errors='replace')[:20].decode('cp932', errors='ignore')):
                                    key = _norm_name(alias).casefold()
                                    if key:
                                        self._model_paths.setdefault(key, set()).add(full)
                    except (OSError, UnicodeError, struct.error):
                        continue
                    if 'sizing skeleton for woman' in fl and 'sizing_woman' not in self._key_paths:
                        self._key_paths['sizing_woman'] = full
                    elif 'sizing skeleton for man' in fl and 'sizing_man' not in self._key_paths:
                        self._key_paths['sizing_man'] = full
                    elif '罪袋用ボーン' in f and 'ore_sinsack' not in self._key_paths:
                        self._key_paths['ore_sinsack'] = full

    def get(self, key: str) -> PmxSkeleton | None:
        path = self._key_paths.get(key)
        if not path:
            return None
        if path not in self._cache:
            self._cache[path] = read_pmx_skeleton(path)
        return self._cache[path]

    def load_path(self, path: str) -> PmxSkeleton:
        if path not in self._cache:
            self._cache[path] = read_pmx_skeleton(path)
        return self._cache[path]

    def match(self, model_name: str, filename: str = '', is_male: bool = False,
              has_arm_ik: bool = False, motion_bones=None) -> PmxSkeleton | None:
        """Resolve source identity before considering motion bone coverage."""
        paths = self._model_paths.get(_norm_name(model_name).casefold(), set())
        if len(paths) == 1:
            return self.load_path(next(iter(paths)))
        # If multiple outfit copies share the same header (e.g. Izumi/Kaat/SinSack variants),
        # fall through to our canonical a440 rules instead of returning None!
        def _has_tok(haystack: str, tok: str) -> bool:
            if tok.isascii() and len(tok) <= 4 and tok.isalnum():
                return bool(re.search(rf'(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])', haystack))
            return tok in haystack

        def _best_by_bone_overlap(candidate_keys: tuple[str, ...]) -> PmxSkeleton | None:
            cands = [(k, self.get(k)) for k in candidate_keys]
            cands = [(k, sk) for k, sk in cands if sk is not None]
            if not cands:
                return None
            if not motion_bones or len(cands) == 1:
                return cands[0][1]
            bset = {_norm_name(bn) for bn in motion_bones}
            best_sk = cands[0][1]
            best_score = -1.0
            for idx, (_k, sk) in enumerate(cands):
                hits = sum(1 for bn in bset if bn in sk.by_name)
                score = float(hits) - idx * 0.25
                if score > best_score:
                    best_score = score
                    best_sk = sk
            return best_sk

        male_rules = [
            (('male base', '肉男'), ('male_base',)),
            (('maran',), ('maran',)),
            (('daiki', 'ダイキ'), ('daiki',)),
            (('buff sin sack',), ('sinsack',)),
            (('sin sack', 'sinsack', 'ディビット', 'david'), ('sinsack_1822', 'sinsack_1822_noik') if has_arm_ik else ('sinsack_1822', 'sinsack_1822_noik')),
        ]
        female_rules = [
            (('izumi',), ('izumi',)),
            (('kaat',), ('kaat',)),
            (('yyb miku', 'yybmiku'), ('yyb_miku',)),
            (('鏡音リン水着', 'yyb rin bikini'), ('yyb_rin_bik',)),
            (('yyb rin',), ('yyb_rin',)),
            (('gumi',), ('gumi',)),
            (('kanon', 'カノン'), ('kanon',)),
            (('baltimore',), ('baltimore',)),
            (('shk haku',), ('shk_haku',)),
            (('カスタム少女', 'カス子'), ('custom_girl',)),
        ]
        # Strictly respect gender so female VMDs never accidentally fall into male_rules
        rules = male_rules if is_male else female_rules

        for hay in (model_name.lower(), filename.lower()):
            if not hay:
                continue
            for tokens, keys in rules:
                if any(_has_tok(hay, tok) for tok in tokens):
                    sk = _best_by_bone_overlap(keys)
                    if sk is not None:
                        return sk

        return None
