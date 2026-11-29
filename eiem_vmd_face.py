"""Map VMD morphs to native controls and optionally preview their Avatar coefficients."""
import json
import math
from pathlib import Path

from mathutils import Matrix, Quaternion, Vector


def _both(prefix):
    return (prefix + '_L_ctrl', prefix + '_R_ctrl')


FACE_CONTROLS = {
    **{source: ('mouth_' + target + '_normal_ctrl',) for source, target in zip('あいうえお', 'aiueo')},
    'まばたき': _both('eye_thinkcloseeyes_a'),
    'ウィンク': ('eye_thinkcloseeyes_a_L_ctrl',),
    'ウィンク2': ('eye_thinkcloseeyes_a_L_ctrl',),
    'ウィンク右': ('eye_thinkcloseeyes_a_R_ctrl',),
    'ウィンク2右': ('eye_thinkcloseeyes_a_R_ctrl',),
    'はぅ': _both('eye_thinkcloseeyes_a'),
    '笑い': _both('eye_relax_a'),
    'なごみ': _both('eye_relax_a'),
    '悲しい': _both('eye_relax_a'),
    'びっくり': _both('eye_relax_a'),
    'じーっ': _both('eye_attack_a'),
    '上': _both('brow_offset_u'),
    '下': _both('brow_offset_d'),
    '前': _both('brow_offset_d'),
    '怒り': _both('brow_attack_a'),
    '真面目': _both('brow_attack_a'),
    '困る': _both('brow_relax_a'),
    'にこり': _both('brow_relax_a'),
}

CONTROL_PREFIX = 'EFF 表情 · '


def control_path(name):
    return '["' + CONTROL_PREFIX + name + '"]'


def native_curves(curves):
    prefix = '["' + CONTROL_PREFIX
    result = {}
    for curve in curves:
        if not curve.data_path.startswith(prefix) or not curve.data_path.endswith('"]'):
            continue
        name = curve.data_path[len(prefix):-2]
        if curve.array_index != 0 or name in result:
            raise ValueError('游戏表情通道重复或无效：' + name)
        result[name] = curve
    return result


def ensure_property(rig, name):
    key = CONTROL_PREFIX + name
    if key not in rig:
        rig[key] = 0.0
        rig.id_properties_ui(key).update(min=0.0, max=1.0)


def _vector(row):
    result = Vector(tuple(float(row[axis]) for axis in 'xyz'))
    if not all(map(math.isfinite, result)):
        raise ValueError('游戏表情 Avatar 包含无效向量')
    return result


def _pose(row):
    return tuple(_vector(row[key]) for key in ('position', 'rotation', 'scale'))


def _maya_rotation(rotation):
    x, y, z = map(math.radians, rotation)
    return Quaternion((0, 0, 1), -z) @ Quaternion((0, 1, 0), -y) @ Quaternion((1, 0, 0), x)


def _matrix(pose):
    return Matrix.LocRotScale(pose[0], _maya_rotation(pose[1]), pose[2])


def face_plan(path, controls_to_sample, bones, basis, *, require_matching_rest=True):
    avatar = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    try:
        data = avatar['data']
        refs = {row['rid']: row['data'] for row in avatar['references']['RefIds'] if 'data' in row}
        controls = dict(zip(data['morphMappingNames'], data['morphMappingCfgs'], strict=True))
        rest = {row['boneID']: (bones.get(name), row)
                for name, row in zip(data['allBoneNames'], data['basePoseConfig'], strict=True)}
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError('请选择含完整 SkeletalMorph 数据的角色 Avatar JSON') from error
    if not refs or not any(ref.get('bones') for ref in refs.values() if isinstance(ref, dict)):
        raise ValueError('Avatar JSON 不包含表情骨骼系数，请从 AnimeStudio 的表情 Avatar 导出入口重新导出')
    per_bone = {}
    mapped = set()
    inverse_basis = basis.inverted()
    for control in sorted(set(controls_to_sample) & controls.keys()):
            row = refs.get(controls[control]['rid'])
            if not row:
                raise ValueError('Avatar JSON 缺少表情控制器数据：' + control)
            for delta in row['bones']:
                bone, neutral = rest[delta['boneID']]
                if neutral['boneNameHash'] != delta['boneNameHash']:
                    raise ValueError('Avatar 表情骨骼身份不匹配：' + control)
                if bone is None:
                    continue
                fields = [bone.get('eiem_local_' + key) for key in ('position', 'rotation', 'scale')]
                if any(value is None for value in fields):
                    continue
                values = _pose(delta)
                if not any(component for vector in values for component in vector):
                    continue
                if bone.name not in per_bone:
                    base = _pose(neutral)
                    position, rotation, scale = fields
                    native = Matrix.LocRotScale(Vector(position), Quaternion((rotation[3], *rotation[:3])), Vector(scale))
                    if require_matching_rest and max(abs(value) for row in (_matrix(base) - native) for value in row) > 0.001:
                        raise ValueError('游戏表情 Avatar 与骨架参考姿态不匹配：' + bone.name)
                    per_bone[bone.name] = (base, _matrix(base).inverted(), {})
                per_bone[bone.name][2][control] = values
                mapped.add(control)
    return per_bone, mapped, basis, inverse_basis


def sample_face(curves, plan, frames):
    per_bone, mapped, basis, inverse_basis = plan
    result = {bone: [] for bone in per_bone}
    for frame in frames:
        weights = {name: min(1, max(0, curves[name].evaluate(frame))) for name in mapped}
        for bone, (base, inverse_rest, controls) in per_bone.items():
            p, r, s = (v.copy() for v in base)
            for name, values in controls.items():
                weight = weights[name]
                if weight:
                    p += values[0] * weight
                    r += values[1] * weight
                    s += values[2] * weight
            result[bone].append((basis @ inverse_rest @ _matrix((p, r, s)) @ inverse_basis).decompose())
    return result
