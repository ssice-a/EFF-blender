"""Live parametric SkeletalMorph facial rig solver, storage, presets, baking and 3D picker.

Mirrors Endfield's native SkeletalMorph evaluation:
  - Linear weighted sum of sparse per-bone (deltaPos, deltaRotDeg, deltaScale)
    from `basePoseConfig` in Maya XYZ Euler degrees;
  - Maya Euler -> quaternion order: Qz(-rz) * Qy(-ry) * Qx(+rx);
  - Basis transform into Blender local pose-bone `matrix_basis`;
  - Synchronized auxiliary Mesh Shape Keys (`blendShapeNames`) and optional
    material shader preview nodes (`partType == 32`, e.g. `_EmotionBlend`).

Pure-Python/NumPy core functions work without `bpy` for unit testing.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
import math
from pathlib import Path
import re
import zlib

import numpy as np

try:
    import bpy
    from mathutils import Matrix, Quaternion, Vector
except ImportError:  # pragma: no cover - pure Python test environments
    bpy = None
    Matrix = Quaternion = Vector = None

if __package__:
    from . import eiem_vmd_face
else:
    import eiem_vmd_face

AVATAR_FORMAT = 'EFF_FACE_AVATAR/1'
PRESETS_FORMAT = 'EFF_FACE_PRESETS/1'

CONTROL_PREFIX = eiem_vmd_face.CONTROL_PREFIX  # 'EFF 表情 · '
SHADER_PREFIX = 'EFF 表情材质 · '

PROP_AVATAR_Z = 'eiem_face_avatar_z'
PROP_AVATAR_NAME = 'eiem_face_avatar_name'
PROP_AVATAR_SOURCE = 'eiem_face_avatar_source'
PROP_AVATAR_REV = 'eiem_face_avatar_rev'
PROP_PRESETS_Z = 'eiem_face_presets_z'
PROP_PRESETS_REV = 'eiem_face_presets_rev'
PROP_PICKER_TAG = 'eiem_face_picker'
PROP_PICKER_TARGET = 'eiem_face_picker_target'


def prop_data_path(key: str) -> str:
    """Return a safely escaped Blender RNA IDProperty data_path like `["key"]`."""
    if bpy is not None and hasattr(bpy.utils, 'escape_identifier'):
        return f'["{bpy.utils.escape_identifier(key)}"]'
    escaped = str(key).replace('\\', '\\\\').replace('"', '\\"')
    return f'["{escaped}"]'


def _extract_shader_default(raw_val, vector_index: int = 0) -> float:
    """Extract a finite scalar default from a Unity float or Vector4 defaultValue."""
    val = raw_val
    if isinstance(val, dict):
        axis = ('x', 'y', 'z', 'w')[int(vector_index) % 4]
        val = val.get(axis, val.get(axis.upper(), 0.0))
    elif isinstance(val, (list, tuple)):
        idx = int(vector_index)
        val = val[idx] if 0 <= idx < len(val) else (val[0] if val else 0.0)
    try:
        fv = float(0.0 if val is None else val)
    except (TypeError, ValueError):
        return 0.0
    return fv if math.isfinite(fv) else 0.0

# Same matrix as eiem_blender_addon.unity_transform_matrix_to_blender_basis().
UNITY_TO_BLENDER_BASIS_NP = np.array(
    (
        (-1.0, 0.0, 0.0, 0.0),
        (0.0, 0.0, -1.0, 0.0),
        (0.0, 1.0, 0.0, 0.0),
        (0.0, 0.0, 0.0, 1.0),
    ),
    dtype=np.float64,
)
BLENDER_TO_UNITY_BASIS_NP = np.linalg.inv(UNITY_TO_BLENDER_BASIS_NP)

_SHADER_CONTROL_RE = re.compile(r'^[A-Za-z0-9_]{1,128}$')
_EYE_GAZE_BONE_RE = re.compile(
    r'^(?:eye(?:rt|lt|lf)joint|face(?:rt|lt|lf)(?:iris|pupil|highlight).*joint)$',
    re.IGNORECASE,
)

PART_TYPE_TO_GROUP = {
    1: 'EYE',
    2: 'EYE',
    4: 'BROW',
    8: 'BROW',
    16: 'MOUTH',
    32: 'SHADER',
}

COMMON_CONTROLS = (
    # Eyes - blink & expressions
    'eye_thinkcloseeyes_a_L_ctrl', 'eye_thinkcloseeyes_a_R_ctrl',
    'eye_happy_m_L_ctrl', 'eye_happy_m_R_ctrl',
    'eye_happy_l_L_ctrl', 'eye_happy_l_R_ctrl',
    'eye_happysquint_a_L_ctrl', 'eye_happysquint_a_R_ctrl',
    'eye_sad_m_L_ctrl', 'eye_sad_m_R_ctrl',
    'eye_angry_m_L_ctrl', 'eye_angry_m_R_ctrl',
    'eye_surprised_l_L_ctrl', 'eye_surprised_l_R_ctrl',
    'eye_shy_a_L_ctrl', 'eye_shy_a_R_ctrl',
    'eye_pain_a_L_ctrl', 'eye_pain_a_R_ctrl',
    # Eye gaze
    'eye_offset_u_L_ctrl', 'eye_offset_u_R_ctrl',
    'eye_offset_d_L_ctrl', 'eye_offset_d_R_ctrl',
    'eye_offset_l_L_ctrl', 'eye_offset_l_R_ctrl',
    'eye_offset_r_L_ctrl', 'eye_offset_r_R_ctrl',
    # Brows
    'brow_happy_m_L_ctrl', 'brow_happy_m_R_ctrl',
    'brow_sad_m_L_ctrl', 'brow_sad_m_R_ctrl',
    'brow_angry_m_L_ctrl', 'brow_angry_m_R_ctrl',
    'brow_surprised_m_L_ctrl', 'brow_surprised_m_R_ctrl',
    'brow_worried_a_L_ctrl', 'brow_worried_a_R_ctrl',
    'brow_offset_u_L_ctrl', 'brow_offset_u_R_ctrl',
    'brow_offset_d_L_ctrl', 'brow_offset_d_R_ctrl',
    # Mouth vowels & expressions
    'mouth_a_normal_ctrl', 'mouth_i_normal_ctrl', 'mouth_u_normal_ctrl',
    'mouth_e_normal_ctrl', 'mouth_o_normal_ctrl',
    'mouth_happy_s_ctrl', 'mouth_happy_m_ctrl', 'mouth_happy_l_ctrl',
    'mouth_sad_m_ctrl', 'mouth_angry_m_ctrl',
    'mouth_surprised_l_a_ctrl', 'mouth_shy_a_ctrl', 'mouth_laugh_a_ctrl',
)
COMMON_CONTROLS_SET = frozenset(COMMON_CONTROLS)

_POSE_FIELDS = ('_browValueL', '_browValueR', '_eyeValueL', '_eyeValueR', '_mouthValue', '_otherValue')
_CURVE_FIELDS = ('_browCurveL', '_browCurveR', '_eyeCurveL', '_eyeCurveR', '_mouthCurve', '_otherCurve')

# ---------------------------------------------------------------------------
# Pure Python payload compression & classification helpers
# ---------------------------------------------------------------------------


def encode_payload(data) -> str:
    raw = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return base64.b64encode(zlib.compress(raw, level=6)).decode('ascii')


def decode_payload(encoded):
    if not encoded or not isinstance(encoded, str):
        return None
    try:
        raw = zlib.decompress(base64.b64decode(encoded.encode('ascii')))
        return json.loads(raw.decode('utf-8'))
    except Exception:
        return None


def classify_control_group(name: str, part_type: int = 0) -> str:
    if part_type in PART_TYPE_TO_GROUP:
        return PART_TYPE_TO_GROUP[part_type]
    low = str(name).lower()
    if low.startswith('eye_'):
        return 'EYE'
    if low.startswith('brow_'):
        return 'BROW'
    if low.startswith('mouth_'):
        return 'MOUTH'
    if low.startswith('shader_'):
        return 'SHADER'
    return 'OTHER'


def is_shader_control(name: str, part_type: int = 0) -> bool:
    return part_type == 32 or str(name).lower().startswith('shader_')


def control_property_key(name: str, *, is_shader: bool | None = None) -> str:
    if is_shader is None:
        is_shader = is_shader_control(name)
    return (SHADER_PREFIX if is_shader else CONTROL_PREFIX) + str(name)


def is_eye_gaze_bone(bone_name: str) -> bool:
    return bool(_EYE_GAZE_BONE_RE.fullmatch(str(bone_name)))


def _vec3_tuple(obj, default=(0.0, 0.0, 0.0)):
    if isinstance(obj, (list, tuple)) and len(obj) == 3:
        vals = (float(obj[0]), float(obj[1]), float(obj[2]))
    elif isinstance(obj, dict):
        vals = (float(obj.get('x', default[0])), float(obj.get('y', default[1])), float(obj.get('z', default[2])))
    else:
        vals = tuple(float(v) for v in default)
    if not all(math.isfinite(v) for v in vals):
        raise ValueError('面部配置包含非有限数值向量')
    return vals


# ---------------------------------------------------------------------------
# Avatar & Preset parsers (accept both raw Unity JSON and compact EFF JSON)
# ---------------------------------------------------------------------------


def parse_avatar_document(raw: dict, source_label: str = '') -> dict:
    """Normalize either a raw Unity SkeletalMorphAvatarDataSO JSON or compact EFF_FACE_AVATAR/1."""
    if not isinstance(raw, dict):
        raise ValueError('无效的表情 Avatar JSON：根节点必须是对象')

    # Already canonical compact format?
    if raw.get('format') == AVATAR_FORMAT and isinstance(raw.get('bones'), list) and isinstance(raw.get('controls'), list):
        out = dict(raw)
        if source_label and not out.get('source'):
            out['source'] = str(source_label)
        return out

    data = raw.get('data')
    refs_root = raw.get('references')
    if not isinstance(data, dict) or not isinstance(refs_root, dict):
        raise ValueError('请选择包含完整 SkeletalMorph 数据的角色 Avatar JSON（缺少 data / references）')

    refs = {}
    for row in refs_root.get('RefIds') or ():
        if isinstance(row, dict) and 'rid' in row and isinstance(row.get('data'), dict):
            refs[row['rid']] = row['data']

    bone_names = data.get('allBoneNames') or []
    base_cfg = data.get('basePoseConfig') or []
    if len(bone_names) != len(base_cfg):
        raise ValueError('Avatar JSON 骨骼名称与 basePoseConfig 数量不一致')

    bones = []
    bone_id_to_slot = {}
    for slot, (bname, bcfg) in enumerate(zip(bone_names, base_cfg)):
        bid = int(bcfg['boneID'])
        bhash = int(bcfg.get('boneNameHash', 0))
        pos = _vec3_tuple(bcfg.get('position'), (0.0, 0.0, 0.0))
        rot = _vec3_tuple(bcfg.get('rotation'), (0.0, 0.0, 0.0))
        scale = _vec3_tuple(bcfg.get('scale'), (1.0, 1.0, 1.0))
        bones.append({
            'id': bid,
            'name': str(bname),
            'hash': bhash,
            'pos': [pos[0], pos[1], pos[2]],
            'rot': [rot[0], rot[1], rot[2]],
            'scale': [scale[0], scale[1], scale[2]],
        })
        bone_id_to_slot[bid] = (slot, bhash)

    blendshape_names = [str(n) for n in (data.get('blendShapeNames') or [])]
    ctrl_names = data.get('morphMappingNames') or []
    ctrl_cfgs = data.get('morphMappingCfgs') or data.get('morphConfigs') or []
    if len(ctrl_names) != len(ctrl_cfgs):
        raise ValueError('Avatar JSON 控制器名称与 morphMappingCfgs 数量不一致')

    controls = []
    seen_names = set()
    for cname, cfg in zip(ctrl_names, ctrl_cfgs):
        cname = str(cname)
        if not cname or cname in seen_names:
            continue
        seen_names.add(cname)
        rid = cfg.get('rid') if isinstance(cfg, dict) else None
        row = refs.get(rid, {}) if rid is not None else {}
        part_type = int(row.get('partType', 0) or 0)
        shader_flag = is_shader_control(cname, part_type)
        group = classify_control_group(cname, part_type)

        bone_deltas = []
        for delta in (row.get('bones') or ()):
            bid = int(delta['boneID'])
            if bid not in bone_id_to_slot:
                continue
            slot, expected_hash = bone_id_to_slot[bid]
            dhash = int(delta.get('boneNameHash', expected_hash))
            if expected_hash and dhash and dhash != expected_hash:
                continue
            dp = _vec3_tuple(delta.get('position') or delta.get('pos'), (0.0, 0.0, 0.0))
            dr = _vec3_tuple(delta.get('rotation') or delta.get('rot'), (0.0, 0.0, 0.0))
            ds = _vec3_tuple(delta.get('scale'), (0.0, 0.0, 0.0))
            # Match eiem_vmd_face.face_plan sentinel filter.
            if any(abs(c) > 1.0 for c in dp):
                continue
            if (max(abs(c) for c in dp) <= 1e-7
                    and max(abs(c) for c in dr) <= 1e-6
                    and max(abs(c) for c in ds) <= 1e-7):
                continue
            bone_deltas.append([slot, dp[0], dp[1], dp[2], dr[0], dr[1], dr[2], ds[0], ds[1], ds[2]])

        bs_deltas = []
        for bitem in (row.get('blendShapes') or ()):
            if not isinstance(bitem, dict):
                continue
            bs_id = int(bitem.get('blendShapeID', -1))
            max_w = float(bitem.get('maxWeight', 1.0))
            if 0 <= bs_id < len(blendshape_names) and math.isfinite(max_w) and abs(max_w) > 1e-6:
                bs_deltas.append([bs_id, max_w])

        shader_param = None
        if shader_flag or row.get('shaderParam'):
            sp_ref = row.get('shaderParam')
            sp_data = refs.get(sp_ref.get('rid')) if isinstance(sp_ref, dict) else None
            if not isinstance(sp_data, dict) and '_paramName' in row:
                sp_data = row
            if isinstance(sp_data, dict) and sp_data.get('_paramName'):
                vec_idx = int(row.get('vectorIndex', 0) or 0)
                shader_param = {
                    'name': str(sp_data['_paramName']),
                    'default': _extract_shader_default(sp_data.get('defaultValue', 0.0), vec_idx),
                    'blend_mode': int(sp_data.get('blendMode', 0) or 0),
                    'renderer_mask': int(sp_data.get('_rendererMask', -1) if sp_data.get('_rendererMask') is not None else -1),
                    'vector_index': vec_idx,
                }
                shader_flag = True
                group = 'SHADER'

        active = bool(bone_deltas or bs_deltas or shader_param is not None)
        controls.append({
            'name': cname,
            'part': part_type,
            'group': group,
            'shader': shader_flag,
            'active': active,
            'bones': bone_deltas,
            'blendshapes': bs_deltas,
            'shader_param': shader_param,
        })

    if not any(c['active'] for c in controls):
        raise ValueError('Avatar JSON 不包含有效的表情骨骼/形态键/材质映射系数')

    meta = raw.get('_eff_meta') if isinstance(raw.get('_eff_meta'), dict) else {}
    name = str(raw.get('m_Name') or meta.get('name') or (Path(source_label).stem if source_label else 'FaceAvatar'))
    source = str(meta.get('sourceAvatar') or source_label or name)
    return {
        'format': AVATAR_FORMAT,
        'name': name,
        'source': source,
        'bones': bones,
        'blendshapes': blendshape_names,
        'controls': controls,
    }


def load_avatar_file(filepath) -> tuple[dict, list[dict]]:
    """Read an avatar JSON file; also extract any embedded `_eff_meta.presets` if present."""
    path = Path(filepath)
    raw = json.loads(path.read_text(encoding='utf-8-sig'))
    avatar = parse_avatar_document(raw, source_label=str(path))
    presets = []
    if isinstance(raw, dict):
        meta = raw.get('_eff_meta')
        if isinstance(meta, dict) and isinstance(meta.get('presets'), list):
            presets = parse_presets_document({'format': PRESETS_FORMAT, 'presets': meta['presets']})
    return avatar, presets


def _parse_unity_curve_keys(curve_obj) -> list[list[float]]:
    if not isinstance(curve_obj, dict):
        return []
    m_curve = curve_obj.get('m_Curve') or curve_obj.get('keys') or []
    out = []
    for k in m_curve:
        if not isinstance(k, dict):
            continue
        t = float(k.get('time', 0.0))
        v = float(k.get('value', 0.0))
        in_s = float(k.get('inSlope', 0.0))
        out_s = float(k.get('outSlope', 0.0))
        if not (math.isfinite(t) and math.isfinite(v)):
            continue
        out.append([t, v, in_s if math.isfinite(in_s) else float('inf'), out_s if math.isfinite(out_s) else float('inf')])
    out.sort(key=lambda row: row[0])
    return out


def _parse_single_preset(item: dict, fallback_name: str = '') -> dict | None:
    if not isinstance(item, dict):
        return None
    # Canonical EFF preset entry
    if 'name' in item and ('controls' in item or 'curves' in item):
        name = str(item.get('name') or fallback_name).strip()
        if not name:
            return None
        kind = str(item.get('kind') or ('Anim' if item.get('curves') else 'Pose'))
        controls = {}
        for k, v in (item.get('controls') or {}).items():
            fv = float(v)
            if math.isfinite(fv) and abs(fv) > 1e-6:
                controls[str(k)] = fv
        curves = {}
        for k, keys in (item.get('curves') or {}).items():
            parsed = []
            for row in (keys or ()):
                if isinstance(row, (list, tuple)) and len(row) >= 2:
                    t = float(row[0])
                    v = float(row[1])
                    raw_in = row[2] if len(row) > 2 else 0.0
                    raw_out = row[3] if len(row) > 3 else 0.0
                    in_s = float(0.0 if raw_in is None else raw_in)
                    out_s = float(0.0 if raw_out is None else raw_out)
                    if math.isfinite(t) and math.isfinite(v):
                        parsed.append([t, v, in_s, out_s])
            if parsed:
                parsed.sort(key=lambda r: r[0])
                curves[str(k)] = parsed
        duration = float(item.get('duration', 0.0) or 0.0)
        if curves and duration <= 0.0:
            duration = max((keys[-1][0] for keys in curves.values() if keys), default=0.0)
        return {
            'name': name,
            'kind': kind,
            'custom': bool(item.get('custom', False)),
            'controls': controls,
            'duration': max(0.0, duration),
            'curves': curves,
        }

    # Raw Unity SkeletalMorphPoseSO / SkeletalMorphEmotionSO
    pose_obj = item.get('_pose')
    if isinstance(pose_obj, dict) or any(f in item for f in _POSE_FIELDS):
        src = pose_obj if isinstance(pose_obj, dict) else item
        controls = {}
        for field in _POSE_FIELDS:
            for row in (src.get(field) or ()):
                if not isinstance(row, dict):
                    continue
                cname = row.get('_ctrlName') or row.get('ctrlName')
                val = row.get('_value', row.get('value', 0.0))
                if cname is not None:
                    fv = float(val)
                    if math.isfinite(fv) and abs(fv) > 1e-6:
                        controls[str(cname)] = fv
        name = str(item.get('m_Name') or fallback_name).strip()
        if not name:
            return None
        kind = 'Emotion' if '_blinkInterval' in item else 'Pose'
        return {
            'name': name,
            'kind': kind,
            'custom': False,
            'controls': controls,
            'duration': 0.0,
            'curves': {},
        }

    # Raw Unity SkeletalMorphAnimSO
    if any(f in item for f in _CURVE_FIELDS):
        curves = {}
        for field in _CURVE_FIELDS:
            for row in (item.get(field) or ()):
                if not isinstance(row, dict):
                    continue
                cname = row.get('_ctrlName') or row.get('ctrlName')
                curve_obj = row.get('_curve') or row.get('curve')
                if cname and isinstance(curve_obj, dict):
                    keys = _parse_unity_curve_keys(curve_obj)
                    if keys:
                        curves[str(cname)] = keys
        name = str(item.get('m_Name') or fallback_name).strip()
        if not name or not curves:
            return None
        duration = float(item.get('_duration', 0.0) or 0.0)
        if duration <= 0.0:
            duration = max((keys[-1][0] for keys in curves.values() if keys), default=0.0)
        return {
            'name': name,
            'kind': 'Anim',
            'custom': False,
            'controls': {},
            'duration': max(0.0, duration),
            'curves': curves,
        }
    return None


def parse_presets_document(raw, fallback_name: str = '') -> list[dict]:
    """Parse EFF_FACE_PRESETS/1, a raw Unity Pose/Emotion/Anim JSON, or a list of them."""
    items = []
    if isinstance(raw, list):
        for idx, elem in enumerate(raw):
            parsed = _parse_single_preset(elem, f'{fallback_name}_{idx}' if fallback_name else f'Preset_{idx}')
            if parsed:
                items.append(parsed)
        return items
    if isinstance(raw, dict):
        if isinstance(raw.get('presets'), list):
            return parse_presets_document(raw['presets'], fallback_name)
        parsed = _parse_single_preset(raw, fallback_name)
        if parsed:
            return [parsed]
    return items


def evaluate_unity_curve(keys: list[list[float]], time: float) -> float:
    """Evaluate a Unity Hermite AnimationCurve keyframe array [[t, v, inSlope, outSlope], ...]."""
    if not keys:
        return 0.0
    if time <= keys[0][0]:
        return float(keys[0][1])
    if time >= keys[-1][0]:
        return float(keys[-1][1])
    lo, hi = 1, len(keys) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if time >= keys[mid][0]:
            lo = mid + 1
        else:
            hi = mid
    a = keys[lo - 1]
    b = keys[lo]
    length = b[0] - a[0]
    if length <= 1e-12:
        return float(a[1])
    t = (time - a[0]) / length
    slope_a = float(a[3]) if len(a) > 3 else 0.0
    slope_b = float(b[2]) if len(b) > 2 else 0.0
    if not (math.isfinite(slope_a) and math.isfinite(slope_b)):
        return float(a[1])
    t2 = t * t
    t3 = t2 * t
    return (
        (2.0 * t3 - 3.0 * t2 + 1.0) * a[1]
        + (t3 - 2.0 * t2 + t) * length * slope_a
        + (-2.0 * t3 + 3.0 * t2) * b[1]
        + (t3 - t2) * length * slope_b
    )


# ---------------------------------------------------------------------------
# Vectorized NumPy SkeletalMorph solver (exact Maya XYZ Euler -> Blender basis)
# ---------------------------------------------------------------------------


def maya_euler_to_matrix_batch(rot_deg: np.ndarray) -> np.ndarray:
    """Convert `(N, 3)` Maya XYZ Euler degrees to `(N, 3, 3)` rotation matrices.

    Matches `Q(Z, -rz) * Q(Y, -ry) * Q(X, +rx)` = `Rz(-rz) @ Ry(-ry) @ Rx(+rx)`.
    """
    rad = np.deg2rad(np.asarray(rot_deg, dtype=np.float64))
    ax = rad[:, 0]
    ay = -rad[:, 1]
    az = -rad[:, 2]
    cx, sx = np.cos(ax), np.sin(ax)
    cy, sy = np.cos(ay), np.sin(ay)
    cz, sz = np.cos(az), np.sin(az)

    n = rad.shape[0]
    out = np.empty((n, 3, 3), dtype=np.float64)
    # R = Rz(az) @ Ry(ay) @ Rx(ax)
    out[:, 0, 0] = cz * cy
    out[:, 0, 1] = cz * sy * sx - sz * cx
    out[:, 0, 2] = cz * sy * cx + sz * sx

    out[:, 1, 0] = sz * cy
    out[:, 1, 1] = sz * sy * sx + cz * cx
    out[:, 1, 2] = sz * sy * cx - cz * sx

    out[:, 2, 0] = -sy
    out[:, 2, 1] = cy * sx
    out[:, 2, 2] = cy * cx
    return out


def compose_trs_batch(pos: np.ndarray, rot_deg: np.ndarray, scale: np.ndarray) -> np.ndarray:
    """Build `(N, 4, 4)` LocRotScale matrices in Unity/Maya local bone space."""
    rot = maya_euler_to_matrix_batch(rot_deg)
    n = rot.shape[0]
    mat = np.zeros((n, 4, 4), dtype=np.float64)
    mat[:, :3, :3] = rot * scale[:, np.newaxis, :]
    mat[:, :3, 3] = pos
    mat[:, 3, 3] = 1.0
    return mat


class CompiledAvatar:
    """Pre-compiled dense NumPy evaluator for one character's SkeletalMorph avatar."""

    def __init__(self, avatar_doc: dict, matched_bone_names: dict[str, str] | None = None,
                 basis_np: np.ndarray | None = None):
        self.avatar_doc = avatar_doc
        self.name = str(avatar_doc.get('name', 'FaceAvatar'))
        self.source = str(avatar_doc.get('source', ''))
        self.basis = UNITY_TO_BLENDER_BASIS_NP if basis_np is None else np.asarray(basis_np, dtype=np.float64)
        self.inv_basis = np.linalg.inv(self.basis)

        raw_bones = avatar_doc.get('bones') or []
        slot_to_active_bone = {}
        active_bone_names = []
        base_pos, base_rot, base_scale = [], [], []
        for slot, b in enumerate(raw_bones):
            src_name = str(b['name'])
            if matched_bone_names is not None:
                bl_name = matched_bone_names.get(src_name)
                if not bl_name:
                    continue
            else:
                bl_name = src_name
            slot_to_active_bone[slot] = len(active_bone_names)
            active_bone_names.append(bl_name)
            base_pos.append(b['pos'])
            base_rot.append(b['rot'])
            base_scale.append(b['scale'])

        self.bone_names: tuple[str, ...] = tuple(active_bone_names)
        self.eye_bone_mask = np.array([is_eye_gaze_bone(n) for n in self.bone_names], dtype=bool)
        n_bones = len(self.bone_names)
        if n_bones > 0:
            self.base_pos = np.asarray(base_pos, dtype=np.float64)
            self.base_rot = np.asarray(base_rot, dtype=np.float64)
            self.base_scale = np.asarray(base_scale, dtype=np.float64)
            self.safe_base_scale = np.where(np.abs(self.base_scale) < 1e-8, 1.0, self.base_scale)
            # Blender EditBones strip rest scale, so measure translation/rotation
            # relative to the unscaled rest pose and apply scale as a ratio (s / base_scale).
            unit_scale = np.ones((n_bones, 3), dtype=np.float64)
            base_m = compose_trs_batch(self.base_pos, self.base_rot, unit_scale)
            inv_base_m = np.linalg.inv(base_m)
            # pre_mat[i] = basis @ inv(M_base_unscaled[i])
            self.pre_mat = np.einsum('ab,nbc->nac', self.basis, inv_base_m)
        else:
            self.base_pos = np.zeros((0, 3), dtype=np.float64)
            self.base_rot = np.zeros((0, 3), dtype=np.float64)
            self.base_scale = np.ones((0, 3), dtype=np.float64)
            self.safe_base_scale = np.ones((0, 3), dtype=np.float64)
            self.pre_mat = np.zeros((0, 4, 4), dtype=np.float64)

        self.bs_names: tuple[str, ...] = tuple(str(n) for n in (avatar_doc.get('blendshapes') or ()))
        n_bs = len(self.bs_names)

        self.controls: list[dict] = list(avatar_doc.get('controls') or ())
        self.control_by_name: dict[str, dict] = {c['name']: c for c in self.controls}
        self.active_controls: tuple[dict, ...] = tuple(c for c in self.controls if c.get('active'))

        # Pack bone-affecting controls into compact NumPy tensors
        self.bone_ctrl_names: list[str] = []
        bone_ctrl_rows_p, bone_ctrl_rows_r, bone_ctrl_rows_s = [], [], []
        self.bs_ctrl_names: list[str] = []
        bs_ctrl_rows = []
        self.shader_controls: list[dict] = []

        for ctrl in self.controls:
            cname = ctrl['name']
            b_deltas = ctrl.get('bones') or ()
            if n_bones > 0 and b_deltas:
                dp = np.zeros((n_bones, 3), dtype=np.float64)
                dr = np.zeros((n_bones, 3), dtype=np.float64)
                ds = np.zeros((n_bones, 3), dtype=np.float64)
                touched = False
                for row in b_deltas:
                    active_idx = slot_to_active_bone.get(int(row[0]))
                    if active_idx is None:
                        continue
                    dp[active_idx] += row[1:4]
                    dr[active_idx] += row[4:7]
                    ds[active_idx] += row[7:10]
                    touched = True
                if touched:
                    self.bone_ctrl_names.append(cname)
                    bone_ctrl_rows_p.append(dp)
                    bone_ctrl_rows_r.append(dr)
                    bone_ctrl_rows_s.append(ds)

            bs_deltas = ctrl.get('blendshapes') or ()
            if n_bs > 0 and bs_deltas:
                row_bs = np.zeros(n_bs, dtype=np.float64)
                touched_bs = False
                for bs_idx, max_w in bs_deltas:
                    idx = int(bs_idx)
                    if 0 <= idx < n_bs:
                        row_bs[idx] += float(max_w)
                        touched_bs = True
                if touched_bs:
                    self.bs_ctrl_names.append(cname)
                    bs_ctrl_rows.append(row_bs)

            if ctrl.get('shader') and ctrl.get('shader_param'):
                self.shader_controls.append(ctrl)

        self.bone_ctrl_index = {n: i for i, n in enumerate(self.bone_ctrl_names)}
        self.bs_ctrl_index = {n: i for i, n in enumerate(self.bs_ctrl_names)}
        if bone_ctrl_rows_p:
            self.dpos = np.stack(bone_ctrl_rows_p, axis=0)
            self.drot = np.stack(bone_ctrl_rows_r, axis=0)
            self.dscale = np.stack(bone_ctrl_rows_s, axis=0)
        else:
            self.dpos = np.zeros((0, n_bones, 3), dtype=np.float64)
            self.drot = np.zeros((0, n_bones, 3), dtype=np.float64)
            self.dscale = np.zeros((0, n_bones, 3), dtype=np.float64)
        self.bs_matrix = np.stack(bs_ctrl_rows, axis=0) if bs_ctrl_rows else np.zeros((0, n_bs), dtype=np.float64)

        self.identity_bones = np.broadcast_to(np.eye(4, dtype=np.float64), (n_bones, 4, 4)).copy()

    def evaluate(self, weights: dict[str, float], *, exclude_eye_bones: bool = False):
        """Evaluate all facial bones, corrective BlendShapes and shader params.

        Returns `(bone_matrices, bs_values, shader_values)`:
          - `bone_matrices`: `(N_bones, 4, 4)` float64 local Blender `matrix_basis`
          - `bs_values`: `dict[str, float]` mapping `blendShapeName -> weight in [0, 1]`
          - `shader_values`: `dict[str, float]` mapping shader `_paramName -> value`
        """
        n_bones = len(self.bone_names)
        if n_bones == 0:
            bone_mats = self.identity_bones
        else:
            nz_indices = []
            nz_weights = []
            for cname, val in weights.items():
                idx = self.bone_ctrl_index.get(cname)
                if idx is None:
                    continue
                w = 0.0 if val <= 0.0 else (1.0 if val >= 1.0 else float(val))
                if w > 1e-7:
                    nz_indices.append(idx)
                    nz_weights.append(w)
            if not nz_indices:
                bone_mats = self.identity_bones
            else:
                idx_arr = np.asarray(nz_indices, dtype=np.intp)
                w_arr = np.asarray(nz_weights, dtype=np.float64)
                p = self.base_pos + np.tensordot(w_arr, self.dpos[idx_arr], axes=(0, 0))
                r = self.base_rot + np.tensordot(w_arr, self.drot[idx_arr], axes=(0, 0))
                s = (self.base_scale + np.tensordot(w_arr, self.dscale[idx_arr], axes=(0, 0))) / self.safe_base_scale
                m_target = compose_trs_batch(p, r, s)
                # basis @ inv(M_base_unscaled) @ M_target @ inv(basis)
                bone_mats = np.einsum('nij,njk,kl->nil', self.pre_mat, m_target, self.inv_basis)
                if exclude_eye_bones and np.any(self.eye_bone_mask):
                    bone_mats[self.eye_bone_mask] = np.eye(4, dtype=np.float64)

        bs_values = {}
        if self.bs_names:
            bs_nz_idx = []
            bs_nz_w = []
            for cname, val in weights.items():
                idx = self.bs_ctrl_index.get(cname)
                if idx is None:
                    continue
                w = 0.0 if val <= 0.0 else (1.0 if val >= 1.0 else float(val))
                if w > 1e-7:
                    bs_nz_idx.append(idx)
                    bs_nz_w.append(w)
            if bs_nz_idx:
                totals = np.clip(
                    np.tensordot(
                        np.asarray(bs_nz_w, dtype=np.float64),
                        self.bs_matrix[np.asarray(bs_nz_idx, dtype=np.intp)],
                        axes=(0, 0),
                    ),
                    0.0,
                    1.0,
                )
            else:
                totals = np.zeros(len(self.bs_names), dtype=np.float64)
            for name, value in zip(self.bs_names, totals):
                bs_values[name] = float(value)

        shader_values = {}
        shader_components: dict[str, dict[int, float]] = {}
        for ctrl in self.shader_controls:
            sp = ctrl['shader_param']
            pname = sp['name']
            w = float(weights.get(ctrl['name'], sp.get('default', 0.0)))
            if not math.isfinite(w):
                continue
            v_idx = int(sp.get('vector_index', 0) or 0)
            shader_components.setdefault(pname, {})[v_idx] = w
        for pname, comps in shader_components.items():
            if len(comps) == 1 and 0 in comps:
                shader_values[pname] = comps[0]
            else:
                vec = [0.0, 0.0, 0.0, 0.0]
                for idx, val in comps.items():
                    if 0 <= idx < 4:
                        vec[idx] = val
                shader_values[pname] = tuple(vec)

        return bone_mats, bs_values, shader_values


# ---------------------------------------------------------------------------
# Armature storage & in-process cache
# ---------------------------------------------------------------------------

_SOLVER_CACHE: dict[int, tuple[tuple, CompiledAvatar]] = {}
_PRESETS_CACHE: dict[int, tuple[tuple, list[dict]]] = {}
_LAST_WEIGHTS: dict[int, dict[str, float]] = {}
_LAST_FINGERPRINT: dict[int, tuple] = {}
_LAST_PICKER_VALUES: dict[int, dict[str, float]] = {}
_LAST_SCENE_FRAME: dict[int, tuple[int, float]] = {}
_SUSPEND_DEPTH = 0
_EVALUATING = False


@contextmanager
def suspend_live_solver():
    """Temporarily pause live facial pose evaluation (used during export / baked preview)."""
    global _SUSPEND_DEPTH
    _SUSPEND_DEPTH += 1
    try:
        yield
    finally:
        _SUSPEND_DEPTH = max(0, _SUSPEND_DEPTH - 1)


def is_suspended() -> bool:
    if _SUSPEND_DEPTH > 0 or _EVALUATING:
        return True
    if bpy is not None:
        # Pause during EFF export or legacy baked preview.
        import sys
        for mod_name in ('eiem_blender_addon', (__package__ + '.eiem_blender_addon') if __package__ else ''):
            mod = sys.modules.get(mod_name)
            if mod is not None and getattr(mod, '_EXPORT_IN_PROGRESS', False):
                return True
        for mod_name in ('eiem_shape_animation', (__package__ + '.eiem_shape_animation') if __package__ else ''):
            mod = sys.modules.get(mod_name)
            if mod is not None:
                preview_cls = getattr(mod, 'EFF_OT_animation_preview', None)
                if preview_cls is not None and getattr(preview_cls, '_saved', None):
                    return True
    return False


def invalidate_cache(rig=None):
    if rig is None:
        _SOLVER_CACHE.clear()
        _PRESETS_CACHE.clear()
        _LAST_WEIGHTS.clear()
        _LAST_FINGERPRINT.clear()
        _LAST_PICKER_VALUES.clear()
        _LAST_SCENE_FRAME.clear()
        return
    uid = _rig_uid(rig)
    _SOLVER_CACHE.pop(uid, None)
    _PRESETS_CACHE.pop(uid, None)
    _LAST_WEIGHTS.pop(uid, None)
    _LAST_FINGERPRINT.pop(uid, None)
    _LAST_PICKER_VALUES.pop(uid, None)


def _rig_uid(rig) -> int:
    return int(getattr(rig, 'session_uid', 0) or rig.as_pointer())


def _source_bone_lookup(rig) -> dict[str, str]:
    """Map Endfield canonical bone leaf name -> actual Blender bone name."""
    by_leaf: dict[str, list[str]] = {}
    for bone in rig.data.bones:
        path = bone.get('eiem_path')
        leaf = str(path).rsplit('/', 1)[-1] if path else bone.name
        by_leaf.setdefault(leaf, []).append(bone.name)
    ambiguous = {leaf for leaf, names in by_leaf.items() if len(names) > 1}
    out = {leaf: names[0] for leaf, names in by_leaf.items() if len(names) == 1}
    # Fallback direct match for bones whose Blender name differs from eiem_path leaf,
    # never re-introducing ambiguous leaf names.
    for bone in rig.data.bones:
        if bone.name not in ambiguous:
            out.setdefault(bone.name, bone.name)
    return out


def has_avatar(rig) -> bool:
    return bool(rig and rig.type == 'ARMATURE' and rig.data and rig.data.get(PROP_AVATAR_Z))


def load_avatar_from_rig(rig) -> dict | None:
    if not has_avatar(rig):
        return None
    return decode_payload(rig.data.get(PROP_AVATAR_Z))


def save_avatar_to_rig(rig, avatar_doc: dict):
    rig.data[PROP_AVATAR_Z] = encode_payload(avatar_doc)
    rig.data[PROP_AVATAR_NAME] = str(avatar_doc.get('name', 'FaceAvatar'))
    rig.data[PROP_AVATAR_SOURCE] = str(avatar_doc.get('source', ''))
    rig.data[PROP_AVATAR_REV] = int(rig.data.get(PROP_AVATAR_REV, 0)) + 1
    invalidate_cache(rig)


def clear_avatar_from_rig(rig):
    if rig and rig.data:
        for key in (PROP_AVATAR_Z, PROP_AVATAR_NAME, PROP_AVATAR_SOURCE, PROP_AVATAR_REV):
            if key in rig.data:
                del rig.data[key]
    invalidate_cache(rig)


def load_presets_from_rig(rig) -> list[dict]:
    if not rig or not rig.data or not rig.data.get(PROP_PRESETS_Z):
        return []
    encoded = rig.data.get(PROP_PRESETS_Z)
    if not isinstance(encoded, str):
        return []
    uid = _rig_uid(rig)
    rev = rig.data.get(PROP_PRESETS_REV)
    cache_key = (rev, len(encoded), encoded[:24], encoded[-24:])
    cached = _PRESETS_CACHE.get(uid)
    if cached is not None and cached[0] == cache_key:
        return cached[1]
    data = decode_payload(encoded)
    presets = data if isinstance(data, list) else []
    _PRESETS_CACHE[uid] = (cache_key, presets)
    return presets


def save_presets_to_rig(rig, presets: list[dict]):
    if not presets:
        for key in (PROP_PRESETS_Z, PROP_PRESETS_REV):
            if key in rig.data:
                del rig.data[key]
        _PRESETS_CACHE.pop(_rig_uid(rig), None)
        return
    rig.data[PROP_PRESETS_Z] = encode_payload(presets)
    rig.data[PROP_PRESETS_REV] = int(rig.data.get(PROP_PRESETS_REV, 0)) + 1
    _PRESETS_CACHE.pop(_rig_uid(rig), None)


def merge_presets_to_rig(rig, new_presets: list[dict], *, replace_all: bool = False) -> int:
    existing = [] if replace_all else load_presets_from_rig(rig)
    by_key = {(p['kind'], p['name']): idx for idx, p in enumerate(existing)}
    added = 0
    for preset in new_presets:
        key = (preset.get('kind', 'Pose'), preset['name'])
        if key in by_key:
            existing[by_key[key]] = preset
        else:
            by_key[key] = len(existing)
            existing.append(preset)
        added += 1
    existing.sort(key=lambda p: (0 if p.get('custom') else 1, p.get('kind', 'Pose'), p.get('name', '').casefold()))
    save_presets_to_rig(rig, existing)
    return added


def get_compiled_avatar(rig) -> CompiledAvatar | None:
    if not has_avatar(rig):
        return None
    encoded = rig.data.get(PROP_AVATAR_Z)
    if not isinstance(encoded, str):
        return None
    uid = _rig_uid(rig)
    rev = rig.data.get(PROP_AVATAR_REV)
    bone_sig = (len(rig.data.bones), rev, len(encoded), encoded[:24], encoded[-24:])
    cached = _SOLVER_CACHE.get(uid)
    if cached is not None and cached[0] == bone_sig:
        return cached[1]
    avatar_doc = decode_payload(encoded)
    if not isinstance(avatar_doc, dict):
        return None
    compiled = CompiledAvatar(avatar_doc, matched_bone_names=_source_bone_lookup(rig))
    _SOLVER_CACHE[uid] = (bone_sig, compiled)
    return compiled


def ensure_control_property(rig, name: str, *, is_shader: bool | None = None,
                            default: float = 0.0, soft_min: float = 0.0, soft_max: float = 1.0) -> str:
    if is_shader is None:
        is_shader = is_shader_control(name)
    if is_shader:
        if not _SHADER_CONTROL_RE.fullmatch(str(name)):
            raise ValueError('无效的材质表情通道名：' + str(name))
        key = SHADER_PREFIX + str(name)
        if key not in rig:
            rig[key] = float(default)
            rig.id_properties_ui(key).update(
                min=-100.0, max=100.0, soft_min=float(soft_min), soft_max=float(soft_max)
            )
        return key
    return eiem_vmd_face.ensure_property(rig, name)


def ensure_avatar_properties(rig, compiled: CompiledAvatar, *, active_only: bool = True):
    """Ensure Blender custom properties exist on `rig` for active controls so UI sliders bind cleanly."""
    targets = compiled.active_controls if active_only else compiled.controls
    for ctrl in targets:
        if ctrl.get('shader'):
            sp = ctrl.get('shader_param') or {}
            pname = str(sp.get('name', ''))
            smax = 10.0 if any(tok in pname.lower() for tok in ('index', 'frame')) else 1.0
            ensure_control_property(
                rig, ctrl['name'], is_shader=True,
                default=float(sp.get('default', 0.0)), soft_min=0.0, soft_max=smax,
            )
        elif eiem_vmd_face.valid_control_name(ctrl['name']):
            ensure_control_property(rig, ctrl['name'], is_shader=False)


def _rig_matches_avatar(rig, avatar_doc: dict, compiled: CompiledAvatar) -> bool:
    if len(compiled.bone_names) > 0:
        return True
    has_bone_deltas = any(bool(c.get('bones')) for c in (avatar_doc.get('controls') or ()))
    if has_bone_deltas:
        return False
    meshes = _bound_meshes(rig)
    if not meshes:
        return False
    if compiled.bs_names:
        bs_set = set(compiled.bs_names)
        if any(obj.data.shape_keys and any(kb.name in bs_set for kb in obj.data.shape_keys.key_blocks) for obj in meshes):
            return True
    return bool(compiled.shader_controls)


def bind_avatar_to_rig(rig, avatar_doc: dict, *, presets: list[dict] | None = None,
                       enable_live: bool = True, ensure_props: bool = True,
                       require_match: bool = False) -> CompiledAvatar:
    probe = CompiledAvatar(avatar_doc, matched_bone_names=_source_bone_lookup(rig))
    if require_match and not _rig_matches_avatar(rig, avatar_doc, probe):
        raise ValueError(f'骨架 {rig.name} 未匹配到表情 Avatar（{probe.name}）的任何面部骨骼')
    save_avatar_to_rig(rig, avatar_doc)
    compiled = get_compiled_avatar(rig)
    if compiled is None:
        raise ValueError('无法编译角色表情 Avatar')
    if ensure_props:
        ensure_avatar_properties(rig, compiled, active_only=True)
    if presets:
        merge_presets_to_rig(rig, presets, replace_all=False)
    if hasattr(rig, 'eiem_face'):
        rig.eiem_face.live_enabled = bool(enable_live)
    evaluate_rig(rig, force=True)
    return compiled


def import_avatar_file(rig, filepath, *, enable_live: bool = True,
                       require_match: bool = False) -> tuple[CompiledAvatar, int]:
    avatar_doc, embedded_presets = load_avatar_file(filepath)
    compiled = bind_avatar_to_rig(
        rig, avatar_doc, presets=embedded_presets,
        enable_live=enable_live, require_match=require_match,
    )
    return compiled, len(embedded_presets)


def import_presets_file(rig, filepath, *, replace_all: bool = False) -> int:
    path = Path(filepath)
    raw = json.loads(path.read_text(encoding='utf-8-sig'))
    parsed = parse_presets_document(raw, fallback_name=path.stem)
    if not parsed:
        raise ValueError('文件中未找到可识别的原生 Pose / Emotion / Anim 表情数据')
    return merge_presets_to_rig(rig, parsed, replace_all=replace_all)


def auto_import_package_face(rig, package_root) -> dict:
    """Auto-load `<root>/face/avatar.json` and `<root>/face/presets.json` on EFFSOURCE import."""
    root = Path(package_root)
    face_dir = root / 'face'
    result = {'avatar': False, 'presets': 0, 'bones': 0, 'controls': 0}
    avatar_path = face_dir / 'avatar.json'
    if avatar_path.is_file():
        compiled, embedded_count = import_avatar_file(rig, avatar_path, enable_live=True, require_match=True)
        result['avatar'] = True
        result['bones'] = len(compiled.bone_names)
        result['controls'] = len(compiled.active_controls)
        result['presets'] += embedded_count
    presets_path = face_dir / 'presets.json'
    if presets_path.is_file() and (result['avatar'] or has_avatar(rig)):
        result['presets'] += import_presets_file(rig, presets_path, replace_all=False)
    return result


def build_legacy_face_plan(rig, controls_to_sample, basis):
    """Build a `(per_bone, mapped, basis, inverse_basis)` plan from embedded Avatar for legacy preview/export."""
    avatar_doc = load_avatar_from_rig(rig)
    if not avatar_doc:
        return None
    bone_map = _source_bone_lookup(rig)
    bones_raw = avatar_doc.get('bones') or []
    wanted = set(controls_to_sample)
    inverse_basis = basis.inverted()
    per_bone = {}
    mapped = set()
    for ctrl in (avatar_doc.get('controls') or ()):
        cname = ctrl['name']
        if cname not in wanted or ctrl.get('shader'):
            continue
        for row in (ctrl.get('bones') or ()):
            slot = int(row[0])
            if slot < 0 or slot >= len(bones_raw):
                continue
            binfo = bones_raw[slot]
            bl_name = bone_map.get(binfo['name'])
            if not bl_name or bl_name not in rig.data.bones:
                continue
            if bl_name not in per_bone:
                base = (Vector(binfo['pos']), Vector(binfo['rot']), Vector(binfo['scale']))
                per_bone[bl_name] = (base, eiem_vmd_face._matrix(base).inverted(), {})
            per_bone[bl_name][2][cname] = (Vector(row[1:4]), Vector(row[4:7]), Vector(row[7:10]))
            mapped.add(cname)
    if not per_bone:
        return None
    return per_bone, mapped, basis, inverse_basis


# ---------------------------------------------------------------------------
# Live evaluation in Blender (bones + corrective Shape Keys + Shader preview)
# ---------------------------------------------------------------------------


def _bound_meshes(rig):
    if bpy is None:
        return ()
    out = []
    for obj in bpy.data.objects:
        if obj.type != 'MESH' or obj.data is None or obj.library is not None or obj.data.library is not None:
            continue
        if obj.find_armature() == rig:
            out.append(obj)
    return out


def _read_rig_weights(rig, compiled: CompiledAvatar, depsgraph=None) -> dict[str, float]:
    source = rig.evaluated_get(depsgraph) if depsgraph is not None else rig
    weights = {}
    for ctrl in compiled.active_controls:
        cname = ctrl['name']
        key = control_property_key(cname, is_shader=bool(ctrl.get('shader')))
        if key in source:
            try:
                val = float(source[key])
            except (TypeError, ValueError):
                val = 0.0
            if math.isfinite(val):
                weights[cname] = val
    return weights


def _apply_mirror_sync(rig, compiled: CompiledAvatar, weights: dict[str, float]) -> dict[str, float]:
    """If the user dragged exactly one sided control, mirror it to its L/R twin."""
    uid = _rig_uid(rig)
    prev = _LAST_WEIGHTS.get(uid)
    if prev is None:
        return weights
    changed = []
    for cname, val in weights.items():
        if abs(val - prev.get(cname, 0.0)) > 1e-6:
            changed.append((cname, val))
    if not changed:
        return weights
    # Only auto-mirror single-side edits (avoid breaking presets or multi-curve keyframes)
    changed_names = {c for c, _ in changed}
    updated = dict(weights)
    for cname, val in changed:
        twin = eiem_vmd_face.mirror_control(cname)
        if not twin or twin in changed_names or twin not in compiled.control_by_name:
            continue
        if not compiled.control_by_name[twin].get('active'):
            continue
        twin_key = ensure_control_property(rig, twin, is_shader=False)
        rig[twin_key] = val
        updated[twin] = val
    return updated


def _apply_shader_preview(meshes, shader_values: dict):
    """Drive preview ShaderNodeValue / group inputs matching Endfield shader emotion params."""
    if not shader_values:
        return
    visited_mats = set()
    for obj in meshes:
        for mat in obj.data.materials:
            if (mat is None or mat.library is not None or mat.as_pointer() in visited_mats
                    or not mat.use_nodes or not mat.node_tree):
                continue
            visited_mats.add(mat.as_pointer())
            for node in mat.node_tree.nodes:
                if node.type == 'VALUE':
                    label = (node.label or node.name).strip()
                    if label in shader_values and node.outputs:
                        target_val = shader_values[label]
                        if isinstance(target_val, tuple):
                            target_val = target_val[0]
                        if abs(float(node.outputs[0].default_value) - float(target_val)) > 1e-6:
                            node.outputs[0].default_value = float(target_val)
                elif node.type == 'GROUP':
                    for inp in node.inputs:
                        if inp.name not in shader_values or not hasattr(inp, 'default_value'):
                            continue
                        target_val = shader_values[inp.name]
                        cur = inp.default_value
                        if isinstance(cur, float):
                            sv = float(target_val[0] if isinstance(target_val, tuple) else target_val)
                            if abs(float(cur) - sv) > 1e-6:
                                inp.default_value = sv
                        elif isinstance(target_val, tuple) and hasattr(cur, '__len__'):
                            n = min(len(cur), len(target_val))
                            if any(abs(float(cur[i]) - float(target_val[i])) > 1e-6 for i in range(n)):
                                for i in range(n):
                                    cur[i] = float(target_val[i])


def evaluate_rig(rig, *, force: bool = False, allow_mirror: bool = False, depsgraph=None) -> bool:
    """Evaluate facial pose onto `rig.pose.bones`, corrective Shape Keys, and Shader preview."""
    global _EVALUATING
    if _EVALUATING:
        return False
    if bpy is None or rig is None or rig.type != 'ARMATURE' or rig.pose is None or rig.library is not None:
        return False
    if is_suspended() and not force:
        return False
    face_cfg = getattr(rig, 'eiem_face', None)
    if face_cfg is not None and not face_cfg.live_enabled and not force:
        return False
    compiled = get_compiled_avatar(rig)
    if compiled is None:
        return False

    uid = _rig_uid(rig)
    _EVALUATING = True
    try:
        picker_overrides = {}
        if face_cfg is not None and face_cfg.picker_rig is not None:
            picker_overrides = sync_picker_to_rig(rig, compiled, depsgraph=depsgraph)

        weights = _read_rig_weights(rig, compiled, depsgraph=None if allow_mirror else depsgraph)
        if picker_overrides:
            weights.update(picker_overrides)
        if allow_mirror and face_cfg is not None and face_cfg.mirror_lr:
            weights = _apply_mirror_sync(rig, compiled, weights)

        exclude_eye = bool(face_cfg.exclude_eye_bones) if face_cfg is not None else False
        fp = (
            exclude_eye,
            tuple((k, round(v, 6)) for k, v in sorted(weights.items()) if abs(v) > 1e-7),
        )
        _LAST_WEIGHTS[uid] = dict(weights)
        if not force and _LAST_FINGERPRINT.get(uid) == fp:
            return False

        bone_mats, bs_values, shader_values = compiled.evaluate(weights, exclude_eye_bones=exclude_eye)
        pose_bones = rig.pose.bones
        for i, bname in enumerate(compiled.bone_names):
            if exclude_eye and compiled.eye_bone_mask[i]:
                continue
            pbone = pose_bones.get(bname)
            if pbone is None:
                continue
            pbone.matrix_basis = Matrix(bone_mats[i].tolist())
        rig.update_tag(refresh={'DATA'})

        meshes = _bound_meshes(rig) if (bs_values or shader_values) else ()
        if bs_values:
            for obj in meshes:
                skeys = obj.data.shape_keys
                if skeys is None:
                    continue
                blocks = skeys.key_blocks
                for bs_name, bs_val in bs_values.items():
                    blk = blocks.get(bs_name)
                    if blk is not None and abs(float(blk.value) - bs_val) > 1e-6:
                        blk.value = bs_val
        if shader_values:
            _apply_shader_preview(meshes, shader_values)

        _LAST_FINGERPRINT[uid] = fp
        return True
    finally:
        _EVALUATING = False


def evaluate_all_rigs(scene, *, force: bool = False, allow_mirror: bool = False, depsgraph=None):
    if bpy is None or is_suspended():
        return
    for obj in scene.objects:
        if obj.type == 'ARMATURE' and has_avatar(obj):
            face_cfg = getattr(obj, 'eiem_face', None)
            if face_cfg is None or face_cfg.live_enabled:
                evaluate_rig(obj, force=force, allow_mirror=allow_mirror, depsgraph=depsgraph)


# ---------------------------------------------------------------------------
# High-level authoring actions (reset, presets, anim FCurve import, INI, bake)
# ---------------------------------------------------------------------------


def _matches_part(ctrl_name: str, part_filter: str, compiled: CompiledAvatar | None = None) -> bool:
    if not part_filter or part_filter == 'ALL':
        return True
    ctrl = compiled.control_by_name.get(ctrl_name) if compiled else None
    group = ctrl['group'] if ctrl else classify_control_group(ctrl_name)
    if part_filter == 'COMMON':
        return ctrl_name in COMMON_CONTROLS_SET or group == 'SHADER'
    return group == part_filter


def reset_rig_face(rig, *, part_filter: str = 'ALL', keyframe: bool = False, frame: int | None = None) -> int:
    compiled = get_compiled_avatar(rig)
    count = 0
    if compiled is not None:
        for ctrl in compiled.active_controls:
            cname = ctrl['name']
            if not _matches_part(cname, part_filter, compiled):
                continue
            is_sh = bool(ctrl.get('shader'))
            default = float((ctrl.get('shader_param') or {}).get('default', 0.0)) if is_sh else 0.0
            key = control_property_key(cname, is_shader=is_sh)
            if key in rig:
                rig[key] = default
                count += 1
                if keyframe and not is_sh:
                    rig.keyframe_insert(data_path=eiem_vmd_face.control_path(cname), frame=frame, group='游戏表情')
    else:
        for cname, key in eiem_vmd_face.rig_face_properties(rig):
            if not _matches_part(cname, part_filter, None):
                continue
            rig[key] = 0.0
            count += 1
            if keyframe:
                rig.keyframe_insert(data_path=eiem_vmd_face.control_path(cname), frame=frame, group='游戏表情')
    evaluate_rig(rig, force=True)
    rig.update_tag()
    return count


def apply_preset_to_rig(rig, preset: dict, *, strength: float = 1.0, mode: str = 'REPLACE',
                        part_filter: str = 'ALL', keyframe: bool = False, frame: int | None = None) -> int:
    """Apply a Pose/Emotion preset (or frame-0 snapshot of an Anim) onto `rig` controls."""
    compiled = get_compiled_avatar(rig)
    controls = dict(preset.get('controls') or {})
    if not controls and preset.get('curves'):
        for cname, keys in preset['curves'].items():
            val = evaluate_unity_curve(keys, 0.0)
            if abs(val) > 1e-6:
                controls[cname] = val
    if mode == 'REPLACE':
        reset_rig_face(rig, part_filter=part_filter, keyframe=False)

    applied = 0
    for cname, raw_val in controls.items():
        if not _matches_part(cname, part_filter, compiled):
            continue
        meta = compiled.control_by_name.get(cname) if compiled else None
        if compiled is not None and (meta is None or not meta.get('active')):
            continue
        is_sh = bool(meta.get('shader')) if meta else is_shader_control(cname)
        if not is_sh and not eiem_vmd_face.valid_control_name(cname):
            continue
        key = ensure_control_property(rig, cname, is_shader=is_sh)
        scaled = float(raw_val) * float(strength)
        if mode == 'ADD':
            val = float(rig.get(key, 0.0)) + scaled
        else:
            val = scaled
        if not is_sh:
            val = min(1.0, max(0.0, val))
        rig[key] = val
        applied += 1
        if keyframe and not is_sh and frame is not None:
            rig.keyframe_insert(data_path=eiem_vmd_face.control_path(cname), frame=frame, group='游戏表情')

    evaluate_rig(rig, force=True)
    rig.update_tag()
    return applied


def capture_current_as_preset(rig, name: str, *, include_shader: bool = True) -> dict:
    """Capture current non-zero facial weights on `rig` as a reusable custom Pose preset."""
    compiled = get_compiled_avatar(rig)
    controls = {}
    if compiled is not None:
        for ctrl in compiled.active_controls:
            is_sh = bool(ctrl.get('shader'))
            if is_sh and not include_shader:
                continue
            key = control_property_key(ctrl['name'], is_shader=is_sh)
            if key in rig:
                val = float(rig[key])
                default = float((ctrl.get('shader_param') or {}).get('default', 0.0)) if is_sh else 0.0
                if math.isfinite(val) and abs(val - default) > 1e-5:
                    controls[ctrl['name']] = round(val, 5)
    else:
        for cname, key in eiem_vmd_face.rig_face_properties(rig):
            val = float(rig[key])
            if math.isfinite(val) and abs(val) > 1e-5:
                controls[cname] = round(val, 5)
    if not controls:
        raise ValueError('当前没有任何非零表情权重可保存')
    return {
        'name': name.strip(),
        'kind': 'Pose',
        'custom': True,
        'controls': controls,
        'duration': 0.0,
        'curves': {},
    }


def _ensure_action_fcurves(rig, *, action_name: str, layer_name: str, merge_into_active: bool = False):
    """Return `(action, slot, fcurves, created_new_action)` compatible with Blender 5.x slotted Actions."""
    anim = rig.animation_data
    if merge_into_active and anim is not None and anim.action is not None:
        action = anim.action
        slot = getattr(anim, 'action_slot', None)
        if hasattr(action, 'layers'):
            if slot is None and hasattr(action, 'slots'):
                slot = next((s for s in action.slots if getattr(s, 'target_id_type', '') == 'OBJECT'), None)
                if slot is None:
                    slot = action.slots.new(id_type='OBJECT', name=rig.name)
            layer = action.layers[0] if len(action.layers) > 0 else action.layers.new(layer_name)
            strip = next((st for st in layer.strips if st.type == 'KEYFRAME'), None)
            if strip is None:
                strip = layer.strips.new(type='KEYFRAME')
            bag = strip.channelbag(slot, ensure=True)
            return action, slot, bag.fcurves, False
        return action, None, action.fcurves, False

    action = bpy.data.actions.new(action_name)
    layer = action.layers.new(layer_name) if hasattr(action, 'layers') else None
    strip = layer.strips.new(type='KEYFRAME') if layer is not None else None
    slot = action.slots.new(id_type='OBJECT', name=rig.name) if hasattr(action, 'slots') else None
    bag = strip.channelbag(slot, ensure=True) if strip is not None and slot is not None else None
    fcurves = bag.fcurves if bag is not None else action.fcurves
    return action, slot, fcurves, True


def load_anim_preset_to_action(rig, preset: dict, *, action_name: str = '',
                               start_frame: int = 1, fps: float | None = None,
                               assign: bool = True, merge_into_active: bool = False):
    """Load a parametric `SkeletalMorphAnimSO` preset onto `rig["EFF 表情 · *"]` FCurves."""
    if bpy is None:
        raise RuntimeError('Blender 环境不可用')
    curves = preset.get('curves') or {}
    if not curves:
        raise ValueError('所选预设不是动态曲线动画（Anim），请使用「应用预设」')
    compiled = get_compiled_avatar(rig)
    scene = bpy.context.scene
    if fps is None:
        fps = scene.render.fps / scene.render.fps_base
    duration = float(preset.get('duration', 0.0) or 0.0)
    if duration <= 0.0:
        duration = max((keys[-1][0] for keys in curves.values() if keys), default=0.0)
    end_frame = max(start_frame + 1, int(round(start_frame + duration * fps)))

    name = action_name.strip() or f'{rig.name}_{preset["name"]}'
    action, slot, fcurves, created_new_action = _ensure_action_fcurves(
        rig, action_name=name, layer_name='表情曲线', merge_into_active=merge_into_active,
    )

    eps_t = 1e-3 / max(float(fps), 1.0)
    created = 0
    for cname, keys in sorted(curves.items()):
        meta = compiled.control_by_name.get(cname) if compiled else None
        if compiled is not None and (meta is None or not meta.get('active')):
            continue
        is_sh = bool(meta.get('shader')) if meta else is_shader_control(cname)
        if not is_sh and not eiem_vmd_face.valid_control_name(cname):
            continue
        key = ensure_control_property(rig, cname, is_shader=is_sh)
        data_path = prop_data_path(key)
        existing_fc = fcurves.find(data_path, index=0) if hasattr(fcurves, 'find') else None
        if existing_fc is not None:
            fcurves.remove(existing_fc)
        fc = fcurves.new(data_path=data_path, index=0)
        raw_times = sorted(
            {0.0, duration}
            | {float(k[0]) for k in keys if 0.0 <= k[0] <= duration}
            | {min(duration, i / float(fps)) for i in range(int(math.ceil(duration * fps)) + 1)}
        )
        sample_times = []
        for t in raw_times:
            if not sample_times or (t - sample_times[-1]) > eps_t:
                sample_times.append(t)
        if sample_times and abs(sample_times[-1] - duration) > eps_t:
            sample_times.append(duration)
        fc.keyframe_points.add(len(sample_times))
        for pt, t in zip(fc.keyframe_points, sample_times):
            val = evaluate_unity_curve(keys, t)
            if not is_sh:
                val = min(1.0, max(0.0, val))
            pt.co = (start_frame + t * fps, val)
            pt.interpolation = 'LINEAR'
        fc.update()
        created += 1

    if created == 0:
        if created_new_action:
            bpy.data.actions.remove(action)
        raise ValueError('该动态表情动画中没有与当前角色匹配的通道')

    if assign:
        anim = rig.animation_data_create()
        if anim.action != action:
            anim.action = action
        if slot is not None and hasattr(anim, 'action_slot'):
            anim.action_slot = slot
        scene.frame_set(start_frame)
        evaluate_rig(rig, force=True)
    return action, created, start_frame, end_frame


_VALID_FACE_MODES = frozenset(('override', 'replace', 'additive'))
_VALID_FACE_SCOPES = frozenset(('mod', 'global'))
_VALID_MATCH_TOKEN_RE = re.compile(r'^(?:\*|[A-Za-z0-9_]{1,128})$')
_MAX_INI_FACE_RULES = 127


def export_face_rule_ini(rig, *, rule_id: str = 'CustomFace', scope: str = 'mod',
                         mode: str = 'override', character: str = '', condition: str = '') -> str:
    """Export current non-zero native facial controls as valid EFF `script_version=2` INI rules."""
    if mode not in _VALID_FACE_MODES:
        raise ValueError(f'无效的表情覆盖模式：{mode}（仅支持 override / replace / additive）')
    if scope not in _VALID_FACE_SCOPES:
        raise ValueError(f'无效的作用域：{scope}（仅支持 mod / global）')
    clean_char = str(character or '').strip()
    if '\n' in clean_char or '\r' in clean_char:
        raise ValueError('角色匹配 match 字段不允许包含换行符')
    if clean_char:
        tokens = [tok.strip() for tok in clean_char.split(',') if tok.strip()]
        if not tokens or any(not _VALID_MATCH_TOKEN_RE.fullmatch(tok) for tok in tokens):
            raise ValueError(f'无效的角色匹配标识：{clean_char}（仅支持 * 或字母/数字/下划线）')
        clean_char = ', '.join(tokens)
    clean_cond = str(condition or '').strip()
    if '\n' in clean_cond or '\r' in clean_cond:
        raise ValueError('触发条件 when 字段不允许包含换行符')

    compiled = get_compiled_avatar(rig)
    rows = []
    if compiled is not None:
        for ctrl in compiled.active_controls:
            if ctrl.get('shader'):
                continue
            cname = ctrl['name']
            if not eiem_vmd_face.valid_control_name(cname):
                continue
            key = control_property_key(cname, is_shader=False)
            if key in rig:
                val = min(1.0, max(0.0, float(rig[key])))
                if val > 1e-4:
                    rows.append((cname, val))
    else:
        for cname, key in eiem_vmd_face.rig_face_properties(rig):
            val = min(1.0, max(0.0, float(rig[key])))
            if val > 1e-4:
                rows.append((cname, val))
    if not rows:
        raise ValueError('当前没有任何非零的原生表情通道（eye_/brow_/mouth_）')
    if len(rows) > _MAX_INI_FACE_RULES:
        raise ValueError(
            f'当前非零表情通道数（{len(rows)}）超过 EFF INI 规则上限（{_MAX_INI_FACE_RULES}），'
            '请精简非零通道或改用动画轨道导出'
        )

    lines = [
        '; Generated by EFF Blender Facial Console (requires script_version=2)',
    ]
    safe_id = re.sub(r'[^A-Za-z0-9_]', '_', rule_id.strip() or 'CustomFace')
    for idx, (cname, val) in enumerate(rows, start=1):
        lines.append(f'[Rule{safe_id}_{idx}]')
        if scope == 'global':
            lines.append('scope = global')
            if clean_char:
                lines.append(f'match = {clean_char}')
        lines.append('target = game.character.face')
        lines.append(f'mode = {mode}')
        if clean_cond:
            lines.append(f'when = {clean_cond}')
        lines.append(f'do = target.face.{cname} = {val:.4f}')
        lines.append('')
    return '\n'.join(lines).rstrip() + '\n'


@contextmanager
def _isolated_face_bake_env(rig, mesh_obj, compiled: CompiledAvatar | None):
    """Isolate facial bone + corrective blendshape deformation from body pose, actions,
    unrelated shape keys, and non-Armature modifiers while baking facial Shape Keys."""
    if mesh_obj.data.library is not None:
        raise ValueError(f'网格 {mesh_obj.name} 是外部链接数据，无法写入形态键')
    prev_active = bpy.context.view_layer.objects.active
    prev_mode = prev_active.mode if prev_active is not None else 'OBJECT'
    switched_mode = False
    if prev_active is not None and prev_mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
        switched_mode = True

    facial_bones = set(compiled.bone_names) if compiled is not None else set()
    corrective_bs = set(compiled.bs_names) if compiled is not None else set()

    anim = rig.animation_data
    saved_action = anim.action if anim is not None else None
    saved_slot = getattr(anim, 'action_slot', None) if anim is not None else None

    saved_body_bones = []
    if rig.pose is not None:
        for pb in rig.pose.bones:
            if pb.name not in facial_bones:
                saved_body_bones.append((pb, pb.matrix_basis.copy()))

    skeys = mesh_obj.data.shape_keys
    saved_show_only = bool(mesh_obj.show_only_shape_key)
    saved_sk_vals = []
    if skeys is not None:
        ref = skeys.reference_key
        for kb in skeys.key_blocks:
            if kb == ref:
                continue
            saved_sk_vals.append((kb, float(kb.value)))

    saved_mods = []
    for mod in mesh_obj.modifiers:
        if mod.type != 'ARMATURE' and mod.show_viewport:
            saved_mods.append((mod, True))

    try:
        if anim is not None and saved_action is not None:
            anim.action = None
        for pb, _mat in saved_body_bones:
            pb.matrix_basis = Matrix.Identity(4)
        mesh_obj.show_only_shape_key = False
        for kb, _val in saved_sk_vals:
            if kb.name not in corrective_bs:
                kb.value = 0.0
        for mod, _vis in saved_mods:
            mod.show_viewport = False
        yield
    finally:
        for mod, vis in saved_mods:
            try:
                mod.show_viewport = vis
            except ReferenceError:
                pass
        for kb, val in saved_sk_vals:
            try:
                kb.value = val
            except ReferenceError:
                pass
        mesh_obj.show_only_shape_key = saved_show_only
        for pb, mat in saved_body_bones:
            try:
                pb.matrix_basis = mat
            except ReferenceError:
                pass
        if anim is not None and saved_action is not None:
            anim.action = saved_action
            if saved_slot is not None and hasattr(anim, 'action_slot'):
                try:
                    anim.action_slot = saved_slot
                except Exception:
                    pass
        if switched_mode and prev_active is not None and prev_active.name in bpy.data.objects:
            try:
                bpy.context.view_layer.objects.active = prev_active
                bpy.ops.object.mode_set(mode=prev_mode)
            except Exception:
                pass


def _bake_evaluated_pose_to_shapekey(rig, mesh_obj, key_name: str, compiled: CompiledAvatar | None):
    mesh = mesh_obj.data
    n_verts = len(mesh.vertices)
    if n_verts == 0:
        raise ValueError('目标网格没有顶点')
    if mesh.shape_keys is not None and mesh.shape_keys.reference_key is not None:
        if key_name == mesh.shape_keys.reference_key.name:
            raise ValueError(f'禁止覆盖基准形态键：{key_name}')
        existing_blk = mesh.shape_keys.key_blocks.get(key_name)
        if existing_blk is not None:
            existing_blk.value = 0.0
    elif key_name == 'Basis':
        raise ValueError('形态键名称不能为 Basis')

    evaluate_rig(rig, force=True)
    depsgraph = bpy.context.evaluated_depsgraph_get()
    depsgraph.update()
    eval_obj = mesh_obj.evaluated_get(depsgraph)
    eval_mesh = eval_obj.to_mesh()
    try:
        if len(eval_mesh.vertices) != n_verts:
            raise ValueError('网格含改变顶点数的修改器（如细分/镜像），无法直接烘焙形态键')
        deformed_co = np.empty(n_verts * 3, dtype=np.float32)
        eval_mesh.vertices.foreach_get('co', deformed_co)
    finally:
        eval_obj.to_mesh_clear()

    if mesh.shape_keys is None:
        mesh_obj.shape_key_add(name='Basis', from_mix=False)
    blocks = mesh.shape_keys.key_blocks
    block = blocks.get(key_name) or mesh_obj.shape_key_add(name=key_name, from_mix=False)
    block.data.foreach_set('co', deformed_co)
    block.value = 0.0
    mesh.update()
    return block


def bake_current_pose_to_shapekey(rig, mesh_obj, key_name: str):
    """Bake the current deformed facial pose of `mesh_obj` into a Blender Shape Key."""
    if bpy is None:
        raise RuntimeError('Blender 环境不可用')
    clean_name = str(key_name or '').strip()
    if not clean_name:
        raise ValueError('请输入有效的形态键名称')
    if mesh_obj is None or mesh_obj.type != 'MESH':
        raise ValueError('请选择一个绑定到当前骨架的网格对象')
    if mesh_obj.find_armature() != rig:
        raise ValueError(f'网格 {mesh_obj.name} 未绑定到骨架 {rig.name}')
    compiled = get_compiled_avatar(rig)
    with _isolated_face_bake_env(rig, mesh_obj, compiled):
        block = _bake_evaluated_pose_to_shapekey(rig, mesh_obj, clean_name, compiled)
    evaluate_rig(rig, force=True)
    return block


def bake_controls_to_shapekeys(rig, mesh_obj, control_names: list[str], *, prefix: str = '') -> int:
    """Batch-bake individual facial controls into Mesh Shape Keys, restoring original weights afterward."""
    compiled = get_compiled_avatar(rig)
    if compiled is None:
        raise ValueError('当前骨架尚未绑定表情 Avatar')
    if mesh_obj is None or mesh_obj.type != 'MESH':
        raise ValueError('请选择一个绑定到当前骨架的网格对象')
    if mesh_obj.find_armature() != rig:
        raise ValueError(f'网格 {mesh_obj.name} 未绑定到骨架 {rig.name}')
    saved_weights = _read_rig_weights(rig, compiled)
    saved_live = bool(rig.eiem_face.live_enabled) if hasattr(rig, 'eiem_face') else True
    count = 0
    try:
        if hasattr(rig, 'eiem_face'):
            rig.eiem_face.live_enabled = True
        with _isolated_face_bake_env(rig, mesh_obj, compiled):
            for cname in control_names:
                ctrl = compiled.control_by_name.get(cname)
                if ctrl is None or ctrl.get('shader') or not ctrl.get('active'):
                    continue
                reset_rig_face(rig, part_filter='ALL')
                key = ensure_control_property(rig, cname, is_shader=False)
                rig[key] = 1.0
                _bake_evaluated_pose_to_shapekey(rig, mesh_obj, f'{prefix}{cname}', compiled)
                count += 1
    finally:
        reset_rig_face(rig, part_filter='ALL')
        for cname, val in saved_weights.items():
            ctrl = compiled.control_by_name.get(cname)
            is_sh = bool(ctrl.get('shader')) if ctrl else is_shader_control(cname)
            rig[control_property_key(cname, is_shader=is_sh)] = val
        if hasattr(rig, 'eiem_face'):
            rig.eiem_face.live_enabled = saved_live
        evaluate_rig(rig, force=True)
    return count


def bake_face_curves_to_bone_action(rig, start_frame: int, end_frame: int, *, action_name: str = ''):
    """Bake current facial control FCurves on `rig` into standard facial Pose Bone TRS FCurves."""
    if bpy is None:
        raise RuntimeError('Blender 环境不可用')
    compiled = get_compiled_avatar(rig)
    if compiled is None:
        raise ValueError('当前骨架尚未绑定表情 Avatar')
    if end_frame < start_frame:
        raise ValueError('结束帧不能小于起始帧')

    scene = bpy.context.scene
    orig_frame = scene.frame_current
    orig_sub = scene.frame_subframe
    frames = list(range(int(start_frame), int(end_frame) + 1))

    # Sample bone matrix_basis per frame using CompiledAvatar directly
    n_bones = len(compiled.bone_names)
    loc_samples = {b: [] for b in compiled.bone_names}
    rot_samples = {b: [] for b in compiled.bone_names}
    scl_samples = {b: [] for b in compiled.bone_names}
    exclude_eye = bool(rig.eiem_face.exclude_eye_bones) if hasattr(rig, 'eiem_face') else False

    with suspend_live_solver():
        try:
            depsgraph = bpy.context.evaluated_depsgraph_get()
            for f in frames:
                scene.frame_set(f)
                weights = _read_rig_weights(rig, compiled, depsgraph=depsgraph)
                bone_mats, _bs, _sh = compiled.evaluate(weights, exclude_eye_bones=exclude_eye)
                for i, bname in enumerate(compiled.bone_names):
                    loc, quat, scl = Matrix(bone_mats[i].tolist()).decompose()
                    loc_samples[bname].append(loc)
                    rot_samples[bname].append(quat)
                    scl_samples[bname].append(scl)
        finally:
            scene.frame_set(orig_frame, subframe=orig_sub)

    name = action_name.strip() or f'{rig.name}_FaceBaked'
    action = bpy.data.actions.new(name)
    layer = action.layers.new('面部骨骼烘焙') if hasattr(action, 'layers') else None
    strip = layer.strips.new(type='KEYFRAME') if layer is not None else None
    slot = action.slots.new(id_type='OBJECT', name=rig.name) if hasattr(action, 'slots') else None
    bag = strip.channelbag(slot, ensure=True) if strip is not None and slot is not None else None
    fcurves = bag.fcurves if bag is not None else action.fcurves

    baked_bones = 0
    for bname in compiled.bone_names:
        locs = loc_samples[bname]
        rots = rot_samples[bname]
        scls = scl_samples[bname]
        # Skip completely static identity bones
        if (all(v.length < 1e-6 for v in locs)
                and all(abs(q.w) > 1.0 - 1e-6 for q in rots)
                and all((s - Vector((1.0, 1.0, 1.0))).length < 1e-6 for s in scls)):
            continue
        pbone = rig.pose.bones.get(bname)
        if pbone is not None:
            pbone.rotation_mode = 'QUATERNION'
        prefix = f'pose.bones["{bname}"]'
        for axis in range(3):
            fc = fcurves.new(f'{prefix}.location', index=axis)
            fc.keyframe_points.add(len(frames))
            for pt, f, v in zip(fc.keyframe_points, frames, locs):
                pt.co = (f, v[axis])
                pt.interpolation = 'LINEAR'
            fc.update()
        # Ensure quaternion sign continuity
        prev_q = None
        aligned_rots = []
        for q in rots:
            qc = q.copy()
            if prev_q is not None and prev_q.dot(qc) < 0.0:
                qc.negate()
            prev_q = qc
            aligned_rots.append(qc)
        for axis in range(4):
            fc = fcurves.new(f'{prefix}.rotation_quaternion', index=axis)
            fc.keyframe_points.add(len(frames))
            for pt, f, q in zip(fc.keyframe_points, frames, aligned_rots):
                pt.co = (f, q[axis])
                pt.interpolation = 'LINEAR'
            fc.update()
        for axis in range(3):
            fc = fcurves.new(f'{prefix}.scale', index=axis)
            fc.keyframe_points.add(len(frames))
            for pt, f, s in zip(fc.keyframe_points, frames, scls):
                pt.co = (f, s[axis])
                pt.interpolation = 'LINEAR'
            fc.update()
        baked_bones += 1

    if baked_bones == 0:
        bpy.data.actions.remove(action)
        raise ValueError('所选帧范围内面部骨骼没有任何运动可烘焙')
    return action, baked_bones


# ---------------------------------------------------------------------------
# Lightweight 3D Viewport Face Picker Rig (no Blender Drivers on game rig!)
# ---------------------------------------------------------------------------

# Each picker entry: (bone_name, (x, z) offset in picker grid, axis_mappings)
# axis_mappings: list of (axis_idx: 0=X or 1=Y(up in bone local), sign: +1/-1, controls: tuple[str, ...])
_PICKER_SPAN = 0.04  # 4 cm drag distance -> weight 1.0
# Front-view layout (character faces -Y: character's right = viewer left = -X, character's left = viewer right = +X)
_PICKER_LAYOUT = (
    ('PK_Brow_R', (-0.06, 0.14), (
        (1, +1.0, ('brow_surprised_m_R_ctrl',)),
        (1, -1.0, ('brow_angry_m_R_ctrl',)),
        (0, -1.0, ('brow_sad_m_R_ctrl',)),
        (0, +1.0, ('brow_happy_m_R_ctrl',)),
    )),
    ('PK_Brow_L', (0.06, 0.14), (
        (1, +1.0, ('brow_surprised_m_L_ctrl',)),
        (1, -1.0, ('brow_angry_m_L_ctrl',)),
        (0, -1.0, ('brow_sad_m_L_ctrl',)),
        (0, +1.0, ('brow_happy_m_L_ctrl',)),
    )),
    ('PK_Eye_R', (-0.06, 0.08), (
        (1, -1.0, ('eye_thinkcloseeyes_a_R_ctrl',)),
        (1, +1.0, ('eye_surprised_l_R_ctrl',)),
        (0, +1.0, ('eye_happy_m_R_ctrl',)),
        (0, -1.0, ('eye_sad_m_R_ctrl',)),
    )),
    ('PK_Eye_L', (0.06, 0.08), (
        (1, -1.0, ('eye_thinkcloseeyes_a_L_ctrl',)),
        (1, +1.0, ('eye_surprised_l_L_ctrl',)),
        (0, +1.0, ('eye_happy_m_L_ctrl',)),
        (0, -1.0, ('eye_sad_m_L_ctrl',)),
    )),
    ('PK_Eye_Gaze', (0.0, 0.08), (
        (1, +1.0, ('eye_offset_u_L_ctrl', 'eye_offset_u_R_ctrl')),
        (1, -1.0, ('eye_offset_d_L_ctrl', 'eye_offset_d_R_ctrl')),
        (0, +1.0, ('eye_offset_l_L_ctrl', 'eye_offset_l_R_ctrl')),
        (0, -1.0, ('eye_offset_r_L_ctrl', 'eye_offset_r_R_ctrl')),
    )),
    ('PK_Mouth_Open', (0.0, 0.01), (
        (1, -1.0, ('mouth_a_normal_ctrl',)),
        (1, +1.0, ('mouth_happy_m_ctrl',)),
        (0, +1.0, ('mouth_i_normal_ctrl',)),
        (0, -1.0, ('mouth_u_normal_ctrl',)),
    )),
    ('PK_Mouth_Mood', (0.0, -0.05), (
        (1, +1.0, ('mouth_happy_l_ctrl',)),
        (1, -1.0, ('mouth_sad_m_ctrl',)),
        (0, +1.0, ('mouth_o_normal_ctrl',)),
        (0, -1.0, ('mouth_angry_m_ctrl',)),
    )),
)


def _find_head_position_local(rig) -> Vector:
    for candidate in ('Bip001 Head', 'head', 'head_mid_jnt', 'head_up_jnt'):
        bone = rig.data.bones.get(candidate)
        if bone is not None:
            return bone.head_local.copy()
    for bone in rig.data.bones:
        if 'head' in bone.name.lower():
            return bone.head_local.copy()
    return Vector((0.0, 0.0, 1.5))


def create_face_picker_rig(rig):
    """Create a lightweight 3D viewport Face Picker Armature parented to `rig` next to the head."""
    if bpy is None:
        raise RuntimeError('Blender 环境不可用')
    compiled = get_compiled_avatar(rig)
    if compiled is None:
        raise ValueError('请先为骨架绑定表情 Avatar 后再生成 3D 表情控制板')
    face_cfg = getattr(rig, 'eiem_face', None)
    if face_cfg is not None and face_cfg.picker_rig is not None and face_cfg.picker_rig.name in bpy.data.objects:
        return face_cfg.picker_rig

    picker_name = f'{rig.name}_FacePicker'
    arm_data = bpy.data.armatures.new(picker_name)
    arm_data.display_type = 'STICK'
    picker_obj = bpy.data.objects.new(picker_name, arm_data)
    picker_obj[PROP_PICKER_TAG] = True
    picker_obj[PROP_PICKER_TARGET] = rig.name
    picker_obj.show_in_front = True

    # Link into the same collection as rig and parent to rig so it tracks rig transforms
    target_col = rig.users_collection[0] if rig.users_collection else bpy.context.scene.collection
    target_col.objects.link(picker_obj)

    head_local = _find_head_position_local(rig)
    picker_obj.parent = rig
    picker_obj.matrix_parent_inverse = Matrix.Identity(4)
    picker_obj.location = head_local + Vector((0.32, 0.0, -0.04))

    prev_active = bpy.context.view_layer.objects.active
    prev_selected = [o for o in bpy.context.selected_objects]
    prev_mode = prev_active.mode if prev_active else 'OBJECT'
    try:
        if prev_active and prev_mode != 'OBJECT':
            bpy.ops.object.mode_set(mode='OBJECT')
        for o in prev_selected:
            o.select_set(False)
        picker_obj.select_set(True)
        bpy.context.view_layer.objects.active = picker_obj
        bpy.ops.object.mode_set(mode='EDIT')
        try:
            frame_bone = arm_data.edit_bones.new('PK_Frame_Root')
            frame_bone.head = Vector((0.0, 0.0, -0.10))
            frame_bone.tail = Vector((0.0, 0.0, 0.20))
            frame_bone.use_deform = False

            for bname, (ox, oz), _mappings in _PICKER_LAYOUT:
                eb = arm_data.edit_bones.new(bname)
                eb.head = Vector((ox, 0.0, oz))
                eb.tail = Vector((ox, 0.0, oz + 0.022))
                eb.parent = frame_bone
                eb.use_deform = False
        finally:
            bpy.ops.object.mode_set(mode='OBJECT')

        # Add Limit Location constraints on picker pose bones (local space within +/- _PICKER_SPAN)
        for bname, _pos, _mappings in _PICKER_LAYOUT:
            pb = picker_obj.pose.bones.get(bname)
            if pb is None:
                continue
            pb.lock_location = (False, False, True)  # X = left/right, Y = bone-up/down in local space
            pb.lock_rotation = (True, True, True)
            pb.lock_rotation_w = True
            pb.lock_scale = (True, True, True)
            con = pb.constraints.new(type='LIMIT_LOCATION')
            con.owner_space = 'LOCAL'
            con.use_min_x = con.use_max_x = True
            con.min_x, con.max_x = -_PICKER_SPAN, _PICKER_SPAN
            con.use_min_y = con.use_max_y = True
            con.min_y, con.max_y = -_PICKER_SPAN, _PICKER_SPAN
            con.use_min_z = con.use_max_z = True
            con.min_z = con.max_z = 0.0
            con.use_transform_limit = True
    except Exception:
        if picker_obj.name in bpy.data.objects:
            bpy.data.objects.remove(picker_obj, do_unlink=True)
        if arm_data.users == 0:
            bpy.data.armatures.remove(arm_data)
        raise
    finally:
        if picker_obj.name in bpy.data.objects:
            picker_obj.select_set(False)
        for o in prev_selected:
            if o.name in bpy.data.objects:
                o.select_set(True)
        if prev_active and prev_active.name in bpy.data.objects:
            bpy.context.view_layer.objects.active = prev_active
            if prev_mode != 'OBJECT':
                try:
                    bpy.ops.object.mode_set(mode=prev_mode)
                except Exception:
                    pass

    if face_cfg is not None:
        face_cfg.picker_rig = picker_obj
    _LAST_PICKER_VALUES.pop(_rig_uid(rig), None)
    return picker_obj


def remove_face_picker_rig(rig) -> bool:
    if bpy is None or rig is None:
        return False
    face_cfg = getattr(rig, 'eiem_face', None)
    targets = []
    if face_cfg is not None and face_cfg.picker_rig is not None:
        targets.append(face_cfg.picker_rig)
        face_cfg.picker_rig = None
    for obj in list(bpy.data.objects):
        if obj.get(PROP_PICKER_TAG) and obj.get(PROP_PICKER_TARGET) == rig.name and obj not in targets:
            targets.append(obj)
    _LAST_PICKER_VALUES.pop(_rig_uid(rig), None)
    removed = False
    for picker in targets:
        if picker is not None and picker.name in bpy.data.objects:
            arm_data = picker.data
            bpy.data.objects.remove(picker, do_unlink=True)
            if arm_data is not None and arm_data.users == 0:
                bpy.data.armatures.remove(arm_data)
            removed = True
    return removed


def _read_picker_controls(picker_obj, compiled: CompiledAvatar, depsgraph=None) -> dict[str, float]:
    eval_picker = picker_obj.evaluated_get(depsgraph) if depsgraph is not None else picker_obj
    pose_bones = eval_picker.pose.bones
    out: dict[str, float] = {}
    for bname, _pos, mappings in _PICKER_LAYOUT:
        pb = pose_bones.get(bname)
        if pb is None:
            continue
        loc = pb.location
        for axis_idx, sign, ctrls in mappings:
            raw = float(loc[axis_idx]) * sign / _PICKER_SPAN
            val = min(1.0, max(0.0, raw))
            for cname in ctrls:
                if cname in compiled.control_by_name and compiled.control_by_name[cname].get('active'):
                    out[cname] = max(out.get(cname, 0.0), val)
    return out


def sync_picker_to_rig(rig, compiled: CompiledAvatar, *, depsgraph=None) -> dict[str, float]:
    """Sync moved 3D Face Picker bones onto rig facial properties and return immediate overrides."""
    face_cfg = getattr(rig, 'eiem_face', None)
    picker = face_cfg.picker_rig if face_cfg is not None else None
    if picker is None or picker.type != 'ARMATURE' or picker.pose is None:
        return {}
    uid = _rig_uid(rig)
    current = _read_picker_controls(picker, compiled, depsgraph=depsgraph)
    prev = _LAST_PICKER_VALUES.get(uid)
    overrides: dict[str, float] = {}
    for cname, val in current.items():
        old_val = 0.0 if prev is None else prev.get(cname, 0.0)
        if abs(val - old_val) > 1e-5:
            key = ensure_control_property(rig, cname, is_shader=False)
            rig[key] = val
            overrides[cname] = val
    _LAST_PICKER_VALUES[uid] = current
    return overrides


def bake_picker_to_controls(rig, start_frame: int, end_frame: int) -> int:
    """Bake 3D Face Picker bone animation over `[start_frame, end_frame]` into `rig` facial FCurves."""
    if bpy is None:
        raise RuntimeError('Blender 环境不可用')
    if int(end_frame) < int(start_frame):
        raise ValueError('结束帧不能小于起始帧')
    face_cfg = getattr(rig, 'eiem_face', None)
    picker = face_cfg.picker_rig if face_cfg is not None else None
    if picker is None:
        raise ValueError('当前骨架没有绑定 3D 表情控制板')
    compiled = get_compiled_avatar(rig)
    if compiled is None:
        raise ValueError('当前骨架尚未绑定表情 Avatar')
    scene = bpy.context.scene
    orig_f, orig_sub = scene.frame_current, scene.frame_subframe
    frames = list(range(int(start_frame), int(end_frame) + 1))
    recorded: dict[str, list[float]] = {}
    with suspend_live_solver():
        try:
            depsgraph = bpy.context.evaluated_depsgraph_get()
            for f in frames:
                scene.frame_set(f)
                vals = _read_picker_controls(picker, compiled, depsgraph=depsgraph)
                for cname, v in vals.items():
                    recorded.setdefault(cname, []).append(v)
        finally:
            scene.frame_set(orig_f, subframe=orig_sub)
    active_items = [(cname, vals) for cname, vals in sorted(recorded.items()) if any(v > 1e-5 for v in vals)]
    if not active_items:
        evaluate_rig(rig, force=True)
        return 0
    action, slot, fcurves, created_new_action = _ensure_action_fcurves(
        rig,
        action_name=f'{rig.name}_FacePickerBake',
        layer_name='表情曲线',
        merge_into_active=True,
    )
    n_frames = len(frames)
    for cname, vals in active_items:
        key = ensure_control_property(rig, cname, is_shader=False)
        data_path = prop_data_path(key)
        existing_fc = fcurves.find(data_path, index=0) if hasattr(fcurves, 'find') else None
        if existing_fc is not None:
            fcurves.remove(existing_fc)
        fc = fcurves.new(data_path=data_path, index=0)
        fc.keyframe_points.add(n_frames)
        flat_co = [0.0] * (n_frames * 2)
        for idx, (f, v) in enumerate(zip(frames, vals)):
            flat_co[idx * 2] = float(f)
            flat_co[idx * 2 + 1] = float(v)
        fc.keyframe_points.foreach_set('co', flat_co)
        fc.update()
        rig[key] = float(vals[0])
    if created_new_action:
        if rig.animation_data is None:
            rig.animation_data_create()
        rig.animation_data.action = action
        if slot is not None and hasattr(rig.animation_data, 'action_slot'):
            rig.animation_data.action_slot = slot
    evaluate_rig(rig, force=True)
    return len(active_items)


# ---------------------------------------------------------------------------
# Blender application handlers
# ---------------------------------------------------------------------------


def _scene_frame_key(scene) -> tuple[int, float]:
    return (int(scene.frame_current), round(float(scene.frame_subframe), 5))


def _is_playing() -> bool:
    try:
        screen = getattr(bpy.context, 'screen', None)
        return bool(screen and screen.is_animation_playing)
    except Exception:
        return False


def _on_depsgraph_update(scene, depsgraph):
    if is_suspended():
        return
    scene_id = int(scene.as_pointer())
    fkey = _scene_frame_key(scene)
    frame_changed = _LAST_SCENE_FRAME.get(scene_id) != fkey
    _LAST_SCENE_FRAME[scene_id] = fkey
    allow_mirror = (not frame_changed) and (not _is_playing())

    updated_ids = None
    if depsgraph is not None and not frame_changed:
        updates = getattr(depsgraph, 'updates', None)
        if updates:
            updated_ids = set()
            for upd in updates:
                uid_obj = getattr(upd, 'id', None)
                if uid_obj is not None:
                    orig = getattr(uid_obj, 'original', uid_obj)
                    updated_ids.add(int(orig.as_pointer()))

    # Fast path: only inspect rigs in scene with embedded avatar that were touched
    for obj in scene.objects:
        if obj.type != 'ARMATURE' or obj.library is not None or not has_avatar(obj):
            continue
        face_cfg = getattr(obj, 'eiem_face', None)
        if face_cfg is not None and not face_cfg.live_enabled:
            continue
        if updated_ids is not None:
            picker = face_cfg.picker_rig if face_cfg is not None else None
            hit = (int(obj.as_pointer()) in updated_ids or int(obj.data.as_pointer()) in updated_ids)
            if not hit and picker is not None:
                hit = (int(picker.as_pointer()) in updated_ids
                       or (picker.data is not None and int(picker.data.as_pointer()) in updated_ids))
            if not hit:
                continue
        evaluate_rig(obj, force=False, allow_mirror=allow_mirror, depsgraph=depsgraph)

def _on_frame_change(scene, depsgraph):
    if is_suspended():
        return
    _LAST_SCENE_FRAME[int(scene.as_pointer())] = _scene_frame_key(scene)
    # Never mirror-overwrite during animation playback / timeline scrubbing
    evaluate_all_rigs(scene, force=False, allow_mirror=False, depsgraph=depsgraph)


def _on_load_post(_filepath):
    invalidate_cache(None)


def _on_undo_redo_post(_scene=None):
    invalidate_cache(None)
    if bpy is not None and getattr(bpy.context, 'scene', None) is not None:
        evaluate_all_rigs(bpy.context.scene, force=True, allow_mirror=False)


if bpy is not None:
    _on_depsgraph_update = bpy.app.handlers.persistent(_on_depsgraph_update)
    _on_frame_change = bpy.app.handlers.persistent(_on_frame_change)
    _on_load_post = bpy.app.handlers.persistent(_on_load_post)
    _on_undo_redo_post = bpy.app.handlers.persistent(_on_undo_redo_post)


def register_handlers():
    if bpy is None:
        return
    if _on_depsgraph_update not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_on_depsgraph_update)
    if _on_frame_change not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(_on_frame_change)
    if _on_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load_post)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        if _on_undo_redo_post not in handlers:
            handlers.append(_on_undo_redo_post)


def unregister_handlers():
    if bpy is None:
        return
    if _on_depsgraph_update in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_on_depsgraph_update)
    if _on_frame_change in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.remove(_on_frame_change)
    if _on_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load_post)
    for handlers in (bpy.app.handlers.undo_post, bpy.app.handlers.redo_post):
        if _on_undo_redo_post in handlers:
            handlers.remove(_on_undo_redo_post)
    invalidate_cache(None)
