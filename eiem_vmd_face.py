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
    data = avatar.get('data', {})
    names = data.get('morphMappingNames', ())
    # Filter out 0-bone (NO-OP) Endfield morph controls so fallback chain automatically picks
    # populated controls (e.g. mouth_laugh_a is 0-bone on 47/74 avatars, brow_offset_* on endminf!).
    refs = avatar.get('references', {}).get('RefIds', ())
    rid_has_effect = {}
    if isinstance(refs, list):
        for entry in refs:
            rid = entry.get('rid')
            edata = entry.get('data')
            if rid is None or not isinstance(edata, dict):
                continue
            bones = edata.get('bones')
            blendshapes = edata.get('blendShapes')
            if isinstance(bones, list) or isinstance(blendshapes, list):
                has_delta = bool(blendshapes)
                if not has_delta and isinstance(bones, list):
                    for b in bones:
                        pos = b.get('position') or b.get('pos') or {}
                        rot = b.get('rotation') or b.get('rot') or {}
                        sc = b.get('scale') or {}
                        if (any(abs(float(pos.get(ax, 0.0))) > 1e-6 for ax in ('x', 'y', 'z')) or
                            any(abs(float(rot.get(ax, 0.0))) > 1e-5 for ax in ('x', 'y', 'z')) or
                            any(abs(float(sc.get(ax, 0.0))) > 1e-6 for ax in ('x', 'y', 'z'))):
                            has_delta = True
                            break
                rid_has_effect[rid] = has_delta
    cfgs = data.get('morphMappingCfgs') or data.get('morphConfigs') or ()
    if rid_has_effect and isinstance(cfgs, list) and len(cfgs) == len(names):
        valid = []
        for name, cfg in zip(names, cfgs):
            if not valid_control_name(name):
                continue
            rid = cfg.get('rid') if isinstance(cfg, dict) else None
            if rid is None or rid_has_effect.get(rid, True):
                valid.append(name)
        return frozenset(valid)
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


_FACE_SCALE_OFFSET_PREFIXES = (
    'mouth_scale_', 'mouth_offset_',
    'eye_scale_', 'eye_offset_', 'eye_lowereyelid_', 'eye_highlight', 'eye_highligh',
    'brow_offset_',
)

_VOWELS = ('a', 'i', 'u', 'e', 'o')
_VOWEL_NORMAL_CTRLS = tuple(f'mouth_{v}_normal_ctrl' for v in _VOWELS)
_MOOD_NAMES = ('happy', 'sad', 'angry', 'surprised')
_CLOSED_MOUTH_TO_MOOD = {
    # Happy / smile / playful closed mouths -> mouth_[aiueo]_happy_ctrl
    'mouth_happy_s_ctrl': 'happy',
    'mouth_happy_m_ctrl': 'happy',
    'mouth_happy_l_ctrl': 'happy',
    'mouth_happysquint_a_ctrl': 'happy',
    'mouth_favour_a_ctrl': 'happy',
    'mouth_shy_a_ctrl': 'happy',
    'mouth_confidence_a_ctrl': 'happy',
    # Sad / worried / pain closed mouths -> mouth_[aiueo]_sad_ctrl
    'mouth_sad_s_ctrl': 'sad',
    'mouth_sad_m_ctrl': 'sad',
    'mouth_sad_l_ctrl': 'sad',
    'mouth_worried_a_ctrl': 'sad',
    'mouth_pain_a_ctrl': 'sad',
    'mouth_afraid_s_ctrl': 'sad',
    'mouth_afraid_l_ctrl': 'sad',
    # Angry / serious / disdain closed mouths -> mouth_[aiueo]_angry_ctrl
    'mouth_angry_s_ctrl': 'angry',
    'mouth_angry_m_ctrl': 'angry',
    'mouth_angry_l_ctrl': 'angry',
    'mouth_serious_a_ctrl': 'angry',
    'mouth_attack_a_ctrl': 'angry',
    'mouth_attack_b_ctrl': 'angry',
    'mouth_despise_a_ctrl': 'angry',
    'mouth_disdain_a_ctrl': 'angry',
    'mouth_contempt_a_ctrl': 'angry',
    'mouth_tsundere_a_ctrl': 'angry',
    # Puzzled / small surprised -> mouth_[aiueo]_surprised_ctrl (keep wide-open mouth_laugh_a & mouth_surprised_l_* open!)
    'mouth_surprised_s_a_ctrl': 'surprised',
    'mouth_surprised_s_b_ctrl': 'surprised',
    'mouth_puzzle_a_ctrl': 'surprised',
}
_CLOSED_MOUTH_NEUTRAL = frozenset(('mouth_bizui_a_M_ctrl', 'mouth_thinkclosemouths_a_ctrl'))
_BROW_DOWN_CTRLS = frozenset(('brow_offset_d_L_ctrl', 'brow_offset_d_R_ctrl'))
_BROW_DOWN_MAX = 0.65

# Verified Endfield iris bone travel ranges directly measured on Endfield eyeLfJoint/eyeRtJoint
# (`girl__data_facemorph_avatar_endminf.json`):
#   eye_offset_u: 7.02 deg, eye_offset_d: 10.84 deg, eye_offset_l/r: 10.0 deg (with Euler quadratic deadzone!)
_EYE_GAZE_SIN_UP = math.sin(math.radians(7.02))
_EYE_GAZE_SIN_DOWN = math.sin(math.radians(10.84))
_EYE_GAZE_SIN_LR = math.sin(math.radians(10.0))


def _quat_norm(q):
    w, x, y, z = q
    n = math.sqrt(w * w + x * x + y * y + z * z)
    if n < 1e-8:
        return (1.0, 0.0, 0.0, 0.0)
    inv = 1.0 / n
    return (w * inv, x * inv, y * inv, z * inv)


def _quat_mul(a, b):
    aw, ax, ay, az = a
    bw, bx, by, bz = b
    return (
        aw * bw - ax * bx - ay * by - az * bz,
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
    )


def _quat_slerp(q1, q2, t):
    w1, x1, y1, z1 = q1
    w2, x2, y2, z2 = q2
    dot = w1 * w2 + x1 * x2 + y1 * y2 + z1 * z2
    if dot < 0.0:
        dot = -dot
        w2, x2, y2, z2 = -w2, -x2, -y2, -z2
    if dot > 0.9995:
        return _quat_norm((
            w1 + (w2 - w1) * t,
            x1 + (x2 - x1) * t,
            y1 + (y2 - y1) * t,
            z1 + (z2 - z1) * t,
        ))
    theta0 = math.acos(max(-1.0, min(1.0, dot)))
    sin0 = math.sin(theta0)
    s1 = math.sin((1.0 - t) * theta0) / sin0
    s2 = math.sin(t * theta0) / sin0
    return _quat_norm((
        s1 * w1 + s2 * w2,
        s1 * x1 + s2 * x2,
        s1 * y1 + s2 * y2,
        s1 * z1 + s2 * z2,
    ))


def _sample_vmd_eye_quat_bl(track, frame, interp_fn):
    """Sample a VMD eye bone track at `frame` -> Blender-space unit quaternion (w, x, y, z)."""
    first, second, phase = track.interval(frame)
    qa = first[1]
    q1 = _quat_norm((qa[3], -qa[0], -qa[2], -qa[1]))
    if not phase:
        return q1
    qb = second[1]
    if qa == qb:
        return q1
    q2 = _quat_norm((qb[3], -qb[0], -qb[2], -qb[1]))
    t = interp_fn(second[2], 3, phase) if interp_fn is not None else phase
    return _quat_slerp(q1, q2, t)


def _rotate_neg_y(q):
    """Rotate Blender forward vector (0, -1, 0) by unit quaternion q=(w, x, y, z)."""
    w, x, y, z = q
    # R * (0, -1, 0) = (-2(xy - wz), -(1 - 2(x^2 + z^2)), -2(yz + wx))
    gx = 2.0 * (w * z - x * y)
    gy = -(1.0 - 2.0 * (x * x + z * z))
    gz = -2.0 * (y * z + w * x)
    return gx, gy, gz


def sample_eye_gaze_tracks(bones, frames, *, interp=None, max_weight=0.92, avatar_path='', source_pmx=None):
    """Convert MMD eye-gaze bone tracks (`両目`, `左目`, `右目`) into Endfield `eye_offset_*` tracks.

    In Blender coordinates (+X = char left, -Y = char forward, +Z = up), verified directly against
    Endfield `eyeLfJoint`/`eyeRtJoint` deltas:
      gx > 0 -> eye_offset_l, gx < 0 -> eye_offset_r, gz > 0 -> eye_offset_u, gz < 0 -> eye_offset_d
    Includes Euler dead-zone pre-compensation for Endfield's horizontal eye_offset_l/r controls
    (where w=0.25 produces only 9.6% travel -> pow(r, 0.62) restores accurate linear gaze tracking!).
    """
    tr_both = bones.get('両目')
    tr_left = bones.get('左目')
    tr_right = bones.get('右目')
    if tr_both is None and tr_left is None and tr_right is None:
        return {}
    n_frames = len(frames)
    if n_frames == 0:
        return {}
    avatar_controls = avatar_control_names(avatar_path)
    # Honor source PMX `左目`/`右目` inherit_rate from `両目` (e.g. 0.70 on YYB_Miku, 1.0 on TDA/Izumi)
    rate_l, rate_r = 1.0, 1.0
    if source_pmx is not None and hasattr(source_pmx, 'by_name'):
        for jp_eye, is_l in (('左目', True), ('右目', False)):
            idx = source_pmx.by_name.get(jp_eye)
            if idx is not None:
                eb = source_pmx.bones[idx]
                if eb.inherit_rot and eb.inherit_parent is not None and source_pmx.bones[eb.inherit_parent].name == '両目':
                    if is_l:
                        rate_l = max(0.0, min(1.5, float(eb.inherit_rate)))
                    else:
                        rate_r = max(0.0, min(1.5, float(eb.inherit_rate)))
    out = {
        f'eye_offset_{d}_{s}_ctrl': [0.0] * n_frames
        for s in ('L', 'R') for d in ('u', 'd', 'l', 'r')
    }
    ident = (1.0, 0.0, 0.0, 0.0)
    cap = min(1.0, max(0.0, float(max_weight)))
    for fi, vf in enumerate(frames):
        qb = _sample_vmd_eye_quat_bl(tr_both, vf, interp) if tr_both is not None else ident
        ql = _sample_vmd_eye_quat_bl(tr_left, vf, interp) if tr_left is not None else ident
        qr = _sample_vmd_eye_quat_bl(tr_right, vf, interp) if tr_right is not None else ident
        for side, q_side, rate in (('L', ql, rate_l), ('R', qr, rate_r)):
            qb_eff = _quat_slerp(ident, qb, rate) if (tr_both is not None and abs(rate - 1.0) > 1e-4) else qb
            q_tot = _quat_mul(qb_eff, q_side) if (tr_both is not None and q_side != ident) else (q_side if tr_both is None else qb_eff)
            gx, _gy, gz = _rotate_neg_y(q_tot)
            if gx > 1e-4:
                r = min(1.0, gx / _EYE_GAZE_SIN_LR)
                out[f'eye_offset_l_{side}_ctrl'][fi] = min(cap, r ** 0.62)
            elif gx < -1e-4:
                r = min(1.0, (-gx) / _EYE_GAZE_SIN_LR)
                out[f'eye_offset_r_{side}_ctrl'][fi] = min(cap, r ** 0.62)
            if gz > 1e-4:
                out[f'eye_offset_u_{side}_ctrl'][fi] = min(cap, gz / _EYE_GAZE_SIN_UP)
            elif gz < -1e-4:
                out[f'eye_offset_d_{side}_ctrl'][fi] = min(cap, (-gz) / _EYE_GAZE_SIN_DOWN)
    return {
        k: vals for k, vals in out.items()
        if (avatar_controls is None or k in avatar_controls) and any(v > 1e-4 for v in vals)
    }


def _face_exclusive_group(control: str) -> str:
    """Partition Endfield native SkeletalMorph controls into mutually exclusive additive groups.

    Endfield's SkeletalMorph composes facial bones linearly (`base + sum(delta_i * w_i)`).
    Allowing multiple lip shapes (`mouth_a + mouth_u + mouth_sad_m = 2.93`) or conflicting
    eyelid shapes (`eye_thinkcloseeyes + eye_surprised + eye_shy = 2.25`) to sum above 1.0
    pushes lip/eyelash joints past anatomical bounds (causing lip stretching & lash spikes).
    """
    if control.startswith(_FACE_SCALE_OFFSET_PREFIXES):
        return ''
    if control.startswith('mouth_'):
        return 'mouth_shape'
    if control.startswith('eye_'):
        if control.endswith('_L_ctrl'):
            return 'eye_L'
        if control.endswith('_R_ctrl'):
            return 'eye_R'
        return 'eye_M'
    if control.startswith('brow_'):
        if control.endswith('_L_ctrl'):
            return 'brow_L'
        if control.endswith('_R_ctrl'):
            return 'brow_R'
        return 'brow_M'
    return ''


def _compose_mood_vowels_frame(frame_weights: dict[str, float]) -> None:
    """Route overlapping normal vowels + closed-mouth emotions into Endfield `mouth_[aiueo]_{mood}_ctrl`.

    Prevents singing-while-smiling lip-sync (e.g. `にやり=1.0` + `あ=1.0`) from being halved to 0.5/0.5
    while keeping `sum(mouth_shape) <= 1.0` strictly continuous across open/closed syllables.
    """
    v_sum = 0.0
    for vc in _VOWEL_NORMAL_CTRLS:
        v_sum += frame_weights.get(vc, 0.0)
    if v_sum <= 1e-4:
        return
    mood_sums = {'happy': 0.0, 'sad': 0.0, 'angry': 0.0, 'surprised': 0.0}
    closed_keys = []
    for k, w in frame_weights.items():
        if w <= 1e-6:
            continue
        mood = _CLOSED_MOUTH_TO_MOOD.get(k)
        if mood is not None:
            mood_sums[mood] += w
            closed_keys.append(k)
        elif k in _CLOSED_MOUTH_NEUTRAL:
            closed_keys.append(k)
    if not closed_keys:
        return
    m_total = sum(mood_sums.values())
    # Clamp vowel sum to 1.0 first so closed-mouth attenuation is exact in [0, 1]
    v_scale = 1.0 / v_sum if v_sum > 1.0 else 1.0
    v_clamped = min(1.0, v_sum)
    closed_keep = 1.0 - v_clamped
    for k in closed_keys:
        frame_weights[k] *= closed_keep
    if m_total <= 1e-4:
        return
    mood_blend = min(1.0, m_total)
    inv_m = 1.0 / m_total
    for v, vc in zip(_VOWELS, _VOWEL_NORMAL_CTRLS):
        wv = frame_weights.get(vc, 0.0) * v_scale
        if wv <= 1e-6:
            continue
        frame_weights[vc] = wv * (1.0 - mood_blend)
        for mood in _MOOD_NAMES:
            ms = mood_sums[mood]
            if ms > 1e-6:
                target = f'mouth_{v}_{mood}_ctrl'
                frame_weights[target] = frame_weights.get(target, 0.0) + wv * mood_blend * (ms * inv_m)


def normalize_face_weights(weights: dict[str, float]) -> dict[str, float]:
    """Normalize a single frame's native facial control weights so additive bone sums stay <= 1.0."""
    out = {}
    for ctrl, val in weights.items():
        w = min(1.0, max(0.0, float(val)))
        if ctrl.startswith(('mouth_scale_', 'mouth_offset_')):
            w = min(0.5, w)
        elif ctrl in _BROW_DOWN_CTRLS:
            w = min(_BROW_DOWN_MAX, w)
        if w <= 1e-6:
            continue
        out[ctrl] = w
    _compose_mood_vowels_frame(out)
    groups: dict[str, list[str]] = {}
    for ctrl, w in list(out.items()):
        if w <= 1e-6:
            del out[ctrl]
            continue
        grp = _face_exclusive_group(ctrl)
        if grp:
            groups.setdefault(grp, []).append(ctrl)
    # Closed-eyelid controls (blink / wink) dominate conflicting eyelid shapes & iris gaze offsets
    for side in ('L', 'R'):
        close_key = f'eye_thinkcloseeyes_a_{side}_ctrl'
        close_w = out.get(close_key, 0.0)
        if close_w > 1e-4:
            att = max(0.0, 1.0 - close_w)
            for k in groups.get(f'eye_{side}', ()):
                if k != close_key:
                    out[k] *= att
            for d in ('u', 'd', 'l', 'r'):
                gk = f'eye_offset_{d}_{side}_ctrl'
                if gk in out:
                    out[gk] *= att
    # Proportional normalization per exclusive additive group so sum(w) never exceeds 1.0
    for keys in groups.values():
        if len(keys) <= 1:
            continue
        total = sum(out[k] for k in keys)
        if total > 1.0:
            inv = 1.0 / total
            for k in keys:
                out[k] *= inv
    return {k: v for k, v in out.items() if v > 1e-6}


def normalize_face_tracks(face_tracks: dict[str, list[float]],
                          avatar_controls: set[str] | None = None) -> dict[str, list[float]]:
    """Normalize sampled {native_control: [w_0, ..., w_{N-1}]} frame-by-frame in-place safe copy."""
    if not face_tracks:
        return {}
    names = list(face_tracks.keys())
    n_frames = len(face_tracks[names[0]])
    if n_frames == 0:
        return {k: [] for k in names}

    # Pre-detect whether mood-vowel routing can trigger (any normal vowel + any closed-mouth mood)
    present_vowels = [(v, f'mouth_{v}_normal_ctrl') for v in _VOWELS if f'mouth_{v}_normal_ctrl' in face_tracks]
    present_moods = {}
    present_closed_neutral = [k for k in names if k in _CLOSED_MOUTH_NEUTRAL]
    for k in names:
        m = _CLOSED_MOUTH_TO_MOOD.get(k)
        if m is not None:
            present_moods.setdefault(m, []).append(k)
    do_mood_vowels = bool(present_vowels and (present_moods or present_closed_neutral))

    out = {k: [0.0] * n_frames for k in names}
    valid_mood_vowels: dict[tuple[str, str], str] = {}
    if do_mood_vowels and present_moods:
        for v, vc in present_vowels:
            for mood in present_moods:
                tk = f'mouth_{v}_{mood}_ctrl'
                # Only synthesize mood-vowel control if target avatar actually defines non-empty bones for it;
                # otherwise safely fall back to mouth_{v}_normal_ctrl so lip-sync is never muted!
                if avatar_controls is not None and tk not in avatar_controls:
                    valid_mood_vowels[(v, mood)] = vc
                else:
                    valid_mood_vowels[(v, mood)] = tk
                    if tk not in out:
                        out[tk] = [0.0] * n_frames

    all_names = list(out.keys())
    group_map: dict[str, list[str]] = {}
    mod_keys = set()
    brow_down_keys = set()
    for k in all_names:
        if k.startswith(('mouth_scale_', 'mouth_offset_')):
            mod_keys.add(k)
        elif k in _BROW_DOWN_CTRLS:
            brow_down_keys.add(k)
        grp = _face_exclusive_group(k)
        if grp:
            group_map.setdefault(grp, []).append(k)
    eye_l_close = 'eye_thinkcloseeyes_a_L_ctrl' if 'eye_thinkcloseeyes_a_L_ctrl' in out else ''
    eye_r_close = 'eye_thinkcloseeyes_a_R_ctrl' if 'eye_thinkcloseeyes_a_R_ctrl' in out else ''
    eye_l_closed_gaze = [k for k in ('eye_thinkcloseeyes_a_L_ctrl', 'eye_happy_m_L_ctrl', 'eye_pain_a_L_ctrl') if k in out]
    eye_r_closed_gaze = [k for k in ('eye_thinkcloseeyes_a_R_ctrl', 'eye_happy_m_R_ctrl', 'eye_pain_a_R_ctrl') if k in out]
    eye_l_others = [k for k in group_map.get('eye_L', ()) if k != eye_l_close]
    eye_r_others = [k for k in group_map.get('eye_R', ()) if k != eye_r_close]
    eye_l_gaze = [k for k in (f'eye_offset_{d}_L_ctrl' for d in ('u', 'd', 'l', 'r')) if k in out]
    eye_r_gaze = [k for k in (f'eye_offset_{d}_R_ctrl' for d in ('u', 'd', 'l', 'r')) if k in out]
    multi_groups = [keys for keys in group_map.values() if len(keys) > 1]
    mood_items = list(present_moods.items())
    closed_all = [k for ks in present_moods.values() for k in ks] + present_closed_neutral

    for fi in range(n_frames):
        for k in names:
            v = face_tracks[k][fi]
            if v <= 0.0:
                v = 0.0
            elif k in mod_keys:
                v = 0.5 if v > 0.5 else v
            elif k in brow_down_keys:
                v = _BROW_DOWN_MAX if v > _BROW_DOWN_MAX else v
            elif v > 1.0:
                v = 1.0
            out[k][fi] = v

        if do_mood_vowels:
            v_sum = 0.0
            for _v, vc in present_vowels:
                v_sum += out[vc][fi]
            if v_sum > 1e-4:
                v_scale = 1.0 / v_sum if v_sum > 1.0 else 1.0
                closed_keep = 1.0 - (1.0 if v_sum > 1.0 else v_sum)
                m_total = 0.0
                m_vals = []
                for mood, mkeys in mood_items:
                    ms = 0.0
                    for mk in mkeys:
                        ms += out[mk][fi]
                    if ms > 1e-6:
                        m_vals.append((mood, ms))
                        m_total += ms
                for ck in closed_all:
                    out[ck][fi] *= closed_keep
                if m_total > 1e-4:
                    mood_blend = 1.0 if m_total > 1.0 else m_total
                    inv_m = 1.0 / m_total
                    keep_norm = 1.0 - mood_blend
                    for v, vc in present_vowels:
                        wv = out[vc][fi] * v_scale
                        if wv <= 1e-6:
                            continue
                        out[vc][fi] = wv * keep_norm
                        for mood, ms in m_vals:
                            dst_k = valid_mood_vowels.get((v, mood), vc)
                            out[dst_k][fi] += wv * mood_blend * (ms * inv_m)

        if eye_l_close and eye_l_others:
            cw = out[eye_l_close][fi]
            if cw > 1e-4:
                att = 1.0 - cw
                for k in eye_l_others:
                    out[k][fi] *= att
        if eye_l_gaze and eye_l_closed_gaze:
            cw_g = min(1.0, sum(out[k][fi] for k in eye_l_closed_gaze))
            if cw_g > 1e-4:
                att = 1.0 - cw_g
                for k in eye_l_gaze:
                    out[k][fi] *= att
        if eye_r_close and eye_r_others:
            cw = out[eye_r_close][fi]
            if cw > 1e-4:
                att = 1.0 - cw
                for k in eye_r_others:
                    out[k][fi] *= att
        if eye_r_gaze and eye_r_closed_gaze:
            cw_g = min(1.0, sum(out[k][fi] for k in eye_r_closed_gaze))
            if cw_g > 1e-4:
                att = 1.0 - cw_g
                for k in eye_r_gaze:
                    out[k][fi] *= att
        for keys in multi_groups:
            total = 0.0
            for k in keys:
                total += out[k][fi]
            if total > 1.0:
                inv = 1.0 / total
                for k in keys:
                    out[k][fi] *= inv
    # Drop completely zeroed tracks
    return {k: vals for k, vals in out.items() if any(v > 1e-5 for v in vals)}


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
