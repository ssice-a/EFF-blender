"""Data-driven VMD morph lookup table and native Endfield facial preview helpers."""
from functools import lru_cache
import json
import math
from pathlib import Path
import re
import unicodedata

CONTROL_PREFIX = 'EFF 表情 · '
MAP_FORMAT = 'EFF_VMD_FACE_MAP/1'
DEFAULT_MAP_PATH = Path(__file__).with_name('vmd_face_map.json')
_VALID_CONTROL = re.compile(r'^(?:eye|brow|mouth)_[A-Za-z0-9_]{1,122}$')


def normalize_name(name):
    return unicodedata.normalize('NFKC', str(name)).strip()


def valid_control_name(name):
    return bool(_VALID_CONTROL.fullmatch(str(name)))


def mirror_control(name):
    if name.endswith('_L_ctrl'):
        return name[:-7] + '_R_ctrl'
    if name.endswith('_R_ctrl'):
        return name[:-7] + '_L_ctrl'
    return ''


def _validate_targets(entries, label):
    if not isinstance(entries, list):
        raise ValueError('VMD 表情映射目标必须是列表：' + label)
    result = []
    for item in entries:
        if isinstance(item, str):
            control, scale, fallbacks = item, 1.0, ()
        elif isinstance(item, dict):
            control = item.get('control', '')
            scale = float(item.get('scale', 1.0))
            fallbacks = tuple(item.get('fallbacks', ()))
        else:
            raise ValueError('无效的 VMD 表情映射项：' + label)
        if not valid_control_name(control):
            raise ValueError(f'无效的原生表情控制名（{label}）：{control}')
        if not math.isfinite(scale) or scale <= 0.0 or scale > 10.0:
            raise ValueError(f'无效的表情权重倍率（{label}）：{scale}')
        for fallback in fallbacks:
            if not valid_control_name(fallback):
                raise ValueError(f'无效的备选表情控制名（{label}）：{fallback}')
        result.append((control, scale, fallbacks))
    return tuple(result)


def _read_map_document(path):
    raw = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(raw, dict) or raw.get('format') != MAP_FORMAT:
        raise ValueError('无效的 VMD 表情映射表格式，需要 ' + MAP_FORMAT)
    mappings = {}
    for key, value in (raw.get('mappings') or {}).items():
        norm = normalize_name(key)
        if not norm:
            continue
        targets = value.get('targets', []) if isinstance(value, dict) else value
        mappings[norm] = _validate_targets(targets, norm)
    aliases = {}
    for alias, target in (raw.get('aliases') or {}).items():
        norm_alias = normalize_name(alias)
        norm_target = normalize_name(target)
        if norm_alias and norm_target:
            aliases[norm_alias] = norm_target
    catalog = {}
    for group, items in (raw.get('catalog') or {}).items():
        if not isinstance(items, list):
            continue
        valid = [name for name in items if valid_control_name(name)]
        if valid:
            catalog[str(group)] = tuple(dict.fromkeys(valid))
    return mappings, aliases, catalog


def _build_map(mappings, aliases, catalog):
    exact = dict(mappings)
    folded = {k.casefold(): v for k, v in mappings.items()}
    for alias, target in aliases.items():
        resolved = exact.get(target)
        if resolved is None:
            resolved = folded.get(target.casefold())
        if resolved is not None:
            exact.setdefault(alias, resolved)
            folded.setdefault(alias.casefold(), resolved)
    return dict(mappings=mappings, aliases=aliases, exact=exact, folded=folded, catalog=catalog)


@lru_cache(maxsize=8)
def _cached_default_map():
    mappings, aliases, catalog = _read_map_document(DEFAULT_MAP_PATH)
    return _build_map(mappings, aliases, catalog)


def load_face_map(override_path=''):
    base = _cached_default_map()
    if not override_path:
        return base
    extra_mappings, extra_aliases, extra_catalog = _read_map_document(override_path)
    mappings = dict(base['mappings'])
    mappings.update(extra_mappings)
    aliases = dict(base['aliases'])
    aliases.update(extra_aliases)
    catalog = dict(base['catalog'])
    for group, items in extra_catalog.items():
        merged = list(catalog.get(group, ())) + list(items)
        catalog[group] = tuple(dict.fromkeys(merged))
    return _build_map(mappings, aliases, catalog)


def _compat_face_controls():
    table = _cached_default_map()
    return {key: tuple(control for control, _scale, _fb in targets)
            for key, targets in table['exact'].items() if targets}


FACE_CONTROLS = _compat_face_controls()


@lru_cache(maxsize=16)
def _cached_avatar_controls(resolved_path, mtime_ns):
    del mtime_ns
    avatar = json.loads(Path(resolved_path).read_text(encoding='utf-8-sig'))
    names = avatar.get('data', {}).get('morphMappingNames', ())
    return frozenset(name for name in names if valid_control_name(name))


def avatar_control_names(avatar_path):
    if not avatar_path:
        return None
    path = Path(avatar_path)
    if not path.is_file():
        return None
    stat = path.stat()
    return _cached_avatar_controls(str(path.resolve()), stat.st_mtime_ns)


def available_controls(avatar_path='', *, map_path=''):
    avatar_names = avatar_control_names(avatar_path)
    if avatar_names:
        return sorted(avatar_names)
    table = load_face_map(map_path)
    ordered = []
    for group in ('eye', 'brow', 'mouth'):
        ordered.extend(table['catalog'].get(group, ()))
    for group, items in table['catalog'].items():
        if group not in ('eye', 'brow', 'mouth'):
            ordered.extend(items)
    return list(dict.fromkeys(ordered))


def resolve_morph(morph_name, face_map=None, *, avatar_controls=None):
    """Map one VMD morph name to ((native_control, scale), ...)."""
    norm = normalize_name(morph_name)
    if not norm:
        return ()
    direct = norm[len(CONTROL_PREFIX):].strip() if norm.startswith(CONTROL_PREFIX) else norm
    if valid_control_name(direct):
        return ((direct, 1.0),)
    table = _cached_default_map() if face_map is None else face_map
    targets = table['exact'].get(norm)
    if targets is None:
        targets = table['folded'].get(norm.casefold())
    if not targets:
        return ()
    resolved = []
    for control, scale, fallbacks in targets:
        chosen = control
        if avatar_controls is not None and control not in avatar_controls:
            chosen = next((candidate for candidate in fallbacks if candidate in avatar_controls), control)
        resolved.append((chosen, scale))
    return tuple(resolved)


def map_vmd_morphs(morphs, *, avatar_path='', map_path=''):
    """Resolve all VMD morph tracks to {native_control: [(track, scale), ...]}."""
    face_map = load_face_map(map_path)
    avatar_controls = avatar_control_names(avatar_path)
    native_controls = {}
    mapped = set()
    for name in sorted(morphs):
        targets = resolve_morph(name, face_map, avatar_controls=avatar_controls)
        if not targets:
            continue
        mapped.add(name)
        track = morphs[name]
        for control, scale in targets:
            native_controls.setdefault(control, []).append((track, scale))
    return native_controls, mapped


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
    if not valid_control_name(name):
        raise ValueError('无效的原生游戏表情通道名：' + str(name))
    key = CONTROL_PREFIX + name
    if key not in rig:
        rig[key] = 0.0
        rig.id_properties_ui(key).update(min=0.0, max=1.0, soft_min=0.0, soft_max=1.0)
    return key


def rig_face_properties(rig):
    result = []
    for key in sorted(rig.keys()):
        if isinstance(key, str) and key.startswith(CONTROL_PREFIX):
            name = key[len(CONTROL_PREFIX):]
            if valid_control_name(name):
                result.append((name, key))
    return result


def _vector(row):
    from mathutils import Vector
    result = Vector(tuple(float(row[axis]) for axis in 'xyz'))
    if not all(map(math.isfinite, result)):
        raise ValueError('游戏表情 Avatar 包含无效向量')
    return result


def _pose(row):
    return tuple(_vector(row[key]) for key in ('position', 'rotation', 'scale'))


def _maya_rotation(rotation):
    from mathutils import Quaternion
    x, y, z = map(math.radians, rotation)
    return Quaternion((0, 0, 1), -z) @ Quaternion((0, 1, 0), -y) @ Quaternion((1, 0, 0), x)


def _matrix(pose):
    from mathutils import Matrix
    return Matrix.LocRotScale(pose[0], _maya_rotation(pose[1]), pose[2])


def face_plan(path, controls_to_sample, bones, basis, *, require_matching_rest=True):
    from mathutils import Matrix, Quaternion, Vector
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
            if any(abs(component) > 1.0 for component in values[0]):
                continue
            if not any(component for vector in values for component in vector):
                continue
            if bone.name not in per_bone:
                base = _pose(neutral)
                position, rotation, scale = fields
                native = Matrix.LocRotScale(Vector(position), Quaternion((rotation[3], *rotation[:3])), Vector(scale))
                if require_matching_rest and max(abs(value) for row_m in (_matrix(base) - native) for value in row_m) > 0.001:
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
