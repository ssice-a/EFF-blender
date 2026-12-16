"""Unit and real-corpus tests for data-driven VMD facial expression mapping."""
from array import array
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest

BLENDER_DIR = Path(__file__).resolve().parent
REPO_ROOT = BLENDER_DIR.parents[1]
if str(BLENDER_DIR) not in sys.path:
    sys.path.insert(0, str(BLENDER_DIR))

import eiem_vmd
import eiem_vmd_face


def _encode_vmd_morphs(morph_frames):
    """Build a minimal valid VMD byte stream containing only morph keyframes."""
    out = bytearray()
    out.extend(b'Vocaloid Motion Data 0002'.ljust(30, b'\x00'))
    out.extend(b'TestModel'.ljust(20, b'\x00'))
    out.extend(struct.pack('<I', 0))  # 0 bone frames
    out.extend(struct.pack('<I', len(morph_frames)))
    for name, frame, weight in morph_frames:
        raw = name.encode('cp932')
        out.extend(raw[:15].ljust(15, b'\x00'))
        out.extend(struct.pack('<If', int(frame), float(weight)))
    out.extend(struct.pack('<III', 0, 0, 0))  # camera, light, shadow
    return bytes(out)


def _weight_points_pure(tracks, start, end, low, high):
    """Pure-Python mirror of eiem_vmd_import._weight_points for non-Blender tests."""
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
    return [(frame, min(high, max(low, *(track.weight(frame) * scale for track, scale in weighted))))
            for frame in frames]


class VmdFaceLookupTests(unittest.TestCase):
    def test_builtin_table_schema_and_all_primary_targets_valid(self):
        table = eiem_vmd_face.load_face_map()
        self.assertGreaterEqual(len(table['mappings']), 50)
        self.assertGreaterEqual(len(table['aliases']), 100)
        for morph, targets in table['mappings'].items():
            for control, scale, fallbacks in targets:
                self.assertTrue(eiem_vmd_face.valid_control_name(control), f'{morph} -> {control}')
                self.assertGreater(scale, 0.0)
                for fb in fallbacks:
                    self.assertTrue(eiem_vmd_face.valid_control_name(fb), f'{morph} fb -> {fb}')
        catalog = eiem_vmd_face.available_controls()
        self.assertGreaterEqual(len(catalog), 150)
        self.assertIn('eye_happy_m_L_ctrl', catalog)
        self.assertIn('mouth_a_normal_ctrl', catalog)
        self.assertIn('brow_worried_a_R_ctrl', catalog)

    def test_all_builtin_primary_targets_exist_in_real_endfield_avatars(self):
        avatar_files = [
            REPO_ROOT / 'bin/local-deployments/20261128-animation-panel/endminf-face.json',
            REPO_ROOT / 'bin/local-deployments/vmd-import/data_facemorph_avatar_mifu.json',
            REPO_ROOT / 'bin/local-deployments/vmd-import/data_facemorph_avatar_sweetpie.json',
        ]
        present = [p for p in avatar_files if p.is_file()]
        if not present:
            self.skipTest('Local Endfield Avatar JSON fixtures not present')
        table = eiem_vmd_face.load_face_map()
        for avatar_path in present:
            controls = eiem_vmd_face.avatar_control_names(avatar_path)
            self.assertIsNotNone(controls)
            for morph, targets in table['mappings'].items():
                for control, _scale, _fb in targets:
                    self.assertIn(control, controls, f'{avatar_path.name} missing primary target {control} for {morph}')
            for group, items in table['catalog'].items():
                for control in items:
                    self.assertIn(control, controls, f'{avatar_path.name} missing catalog {group}:{control}')

    def test_japanese_english_halfwidth_lr_passthrough_and_fallback(self):
        # Japanese + halfwidth + English + case-insensitive
        self.assertEqual(
            eiem_vmd_face.resolve_morph('まばたき２'),
            (('eye_thinkcloseeyes_a_L_ctrl', 1.0), ('eye_thinkcloseeyes_a_R_ctrl', 1.0)),
        )
        self.assertEqual(
            eiem_vmd_face.resolve_morph('ｳｨﾝｸ２右'),
            (('eye_thinkcloseeyes_a_R_ctrl', 1.0),),
        )
        self.assertEqual(
            eiem_vmd_face.resolve_morph('open mouth'),
            (('mouth_a_normal_ctrl', 1.0),),
        )
        self.assertEqual(
            eiem_vmd_face.resolve_morph('SHOCKED LOOK'),
            (('eye_surprised_l_L_ctrl', 1.0), ('eye_surprised_l_R_ctrl', 1.0)),
        )
        # Direct passthrough for native Endfield format (both bare and EFF prefix)
        self.assertEqual(
            eiem_vmd_face.resolve_morph('eye_vertigo_a_ctrl'),
            (('eye_vertigo_a_ctrl', 1.0),),
        )
        self.assertEqual(
            eiem_vmd_face.resolve_morph('EFF 表情 · mouth_happy_l_ctrl'),
            (('mouth_happy_l_ctrl', 1.0),),
        )
        # Avatar-aware fallback when primary control is absent
        restricted_avatar = frozenset({'eye_happysquint_a_L_ctrl', 'eye_happysquint_a_R_ctrl'})
        self.assertEqual(
            eiem_vmd_face.resolve_morph('笑い', avatar_controls=restricted_avatar),
            (('eye_happysquint_a_L_ctrl', 1.0), ('eye_happysquint_a_R_ctrl', 1.0)),
        )
        # L/R mirror helper
        self.assertEqual(eiem_vmd_face.mirror_control('eye_happy_m_L_ctrl'), 'eye_happy_m_R_ctrl')
        self.assertEqual(eiem_vmd_face.mirror_control('brow_sad_s_R_ctrl'), 'brow_sad_s_L_ctrl')
        self.assertEqual(eiem_vmd_face.mirror_control('mouth_a_normal_ctrl'), '')

    def test_custom_user_override_map_and_weighted_clamping(self):
        with tempfile.TemporaryDirectory() as tmp:
            override = Path(tmp) / 'custom_face_map.json'
            override.write_text(json.dumps({
                'format': 'EFF_VMD_FACE_MAP/1',
                'mappings': {
                    'カスタム笑顔': {'targets': [{'control': 'eye_laugh_a_L_ctrl', 'scale': 0.5}]},
                    'まばたき': {'targets': []},  # explicitly disabled
                },
                'aliases': {'custom_smile': 'カスタム笑顔'},
            }, ensure_ascii=False), encoding='utf-8')
            vmd_path = Path(tmp) / 'sample.vmd'
            vmd_path.write_bytes(_encode_vmd_morphs([
                ('custom_smile', 0, 0.0),
                ('custom_smile', 10, 1.0),
                ('まばたき', 5, 1.0),
                ('口角上げ', 0, 0.0),
                ('口角上げ', 10, 3.0),  # real VMD > 1.0 overshoot!
            ]))
            motion = eiem_vmd.read(vmd_path)
            native, mapped = eiem_vmd_face.map_vmd_morphs(motion.morphs, map_path=str(override))
            self.assertNotIn('まばたき', mapped)
            self.assertIn('custom_smile', mapped)
            self.assertIn('口角上げ', mapped)
            self.assertIn('eye_laugh_a_L_ctrl', native)
            pts_custom = _weight_points_pure(native['eye_laugh_a_L_ctrl'], 0, 10, 0.0, 1.0)
            self.assertAlmostEqual(pts_custom[-1][1], 0.5, places=6)
            pts_mouth = _weight_points_pure(native['mouth_happy_m_ctrl'], 0, 10, 0.0, 1.0)
            # Clamping edge at frame 10/3 where 3.0 * (f/10) crosses 1.0
            self.assertTrue(all(0.0 <= v <= 1.0 for _, v in pts_mouth))
            self.assertTrue(any(abs(f - 10.0 / 3.0) < 1e-4 and abs(v - 1.0) < 1e-6 for f, v in pts_mouth))

    def test_real_vmd_corpus_sex_motions(self):
        corpus = Path(r'G:\lmt\_Sex Motions')
        if not corpus.is_dir():
            self.skipTest(r'Real VMD corpus G:\lmt\_Sex Motions not present')
        avatar_path = REPO_ROOT / 'bin/local-deployments/20261128-animation-panel/endminf-face.json'
        avatar_controls = eiem_vmd_face.avatar_control_names(avatar_path) if avatar_path.is_file() else None
        vmd_files = sorted(corpus.rglob('*.vmd'))
        self.assertGreater(len(vmd_files), 100)
        parsed = 0
        with_active_face = 0
        mapped_files = 0
        total_mapped_tracks = 0
        unique_controls = set()
        for path in vmd_files:
            try:
                motion = eiem_vmd.read(path)
            except ValueError:
                continue
            parsed += 1
            active_morphs = {name: tr for name, tr in motion.morphs.items()
                             if any(abs(v) > 1e-4 for v in tr.values)}
            if not active_morphs:
                continue
            with_active_face += 1
            native, mapped = eiem_vmd_face.map_vmd_morphs(
                active_morphs, avatar_path=str(avatar_path) if avatar_path.is_file() else '')
            if not native:
                continue
            mapped_files += 1
            total_mapped_tracks += len(mapped)
            for control, tracks in native.items():
                self.assertTrue(eiem_vmd_face.valid_control_name(control))
                if avatar_controls is not None:
                    self.assertIn(control, avatar_controls)
                unique_controls.add(control)
                end_frame = max(tr.frames[-1] for tr, _ in tracks)
                pts = _weight_points_pure(tracks, 0, max(1, end_frame), 0.0, 1.0)
                self.assertTrue(all(0.0 <= v <= 1.0 for _, v in pts), f'{path.name} -> {control}')
        self.assertGreater(parsed, 500)
        self.assertGreater(mapped_files, 300)
        self.assertGreaterEqual(len(unique_controls), 30)
        print(f'PASS real VMD corpus: parsed={parsed} active_face_files={with_active_face} '
              f'mapped_files={mapped_files} mapped_tracks={total_mapped_tracks} '
              f'unique_endfield_controls={len(unique_controls)}')

    def test_mood_vowel_preservation_and_brow_cap(self):
        # Full smile + singing 'a' -> preserves 100% lip-sync amplitude via mouth_a_happy_ctrl
        w_full = eiem_vmd_face.normalize_face_weights({
            'mouth_happy_m_ctrl': 1.0,
            'mouth_a_normal_ctrl': 1.0,
            'brow_offset_d_L_ctrl': 1.0,
        })
        self.assertAlmostEqual(w_full.get('mouth_a_happy_ctrl', 0.0), 1.0, places=5)
        self.assertNotIn('mouth_happy_m_ctrl', w_full)
        self.assertNotIn('mouth_a_normal_ctrl', w_full)
        self.assertAlmostEqual(w_full.get('brow_offset_d_L_ctrl', 0.0), 0.65, places=5)

        # Half-open singing while smiling -> smooth C0 transition, sum == 1.0
        tracks = eiem_vmd_face.normalize_face_tracks({
            'mouth_happy_m_ctrl': [1.0, 1.0, 1.0],
            'mouth_a_normal_ctrl': [0.0, 0.5, 1.0],
        })
        self.assertAlmostEqual(tracks['mouth_happy_m_ctrl'][0], 1.0, places=5)
        self.assertAlmostEqual(tracks['mouth_happy_m_ctrl'][1], 0.5, places=5)
        self.assertAlmostEqual(tracks['mouth_a_happy_ctrl'][1], 0.5, places=5)
        self.assertAlmostEqual(tracks['mouth_a_happy_ctrl'][2], 1.0, places=5)
        self.assertAlmostEqual(tracks['mouth_happy_m_ctrl'][2], 0.0, places=5)

    def test_eye_gaze_tracks_and_blink_attenuation(self):
        import math
        # MMD quat for +10 deg yaw around +Z in Blender (look character's left, +X):
        # q_bl = (cos(5deg), 0, 0, +sin(5deg)) -> mmd_q = (0, -sin(5deg), 0, cos(5deg))
        ang = math.radians(10.0)
        q_left_mmd = (0.0, -math.sin(ang * 0.5), 0.0, math.cos(ang * 0.5))
        tr = eiem_vmd.Track(array('I', [0, 10]), [((0.0, 0.0, 0.0), q_left_mmd, b'\x14' * 16)] * 2)
        gaze = eiem_vmd_face.sample_eye_gaze_tracks({'両目': tr}, [0.0, 5.0])
        self.assertIn('eye_offset_l_L_ctrl', gaze)
        self.assertIn('eye_offset_l_R_ctrl', gaze)
        self.assertNotIn('eye_offset_r_L_ctrl', gaze)
        self.assertGreater(gaze['eye_offset_l_L_ctrl'][0], 0.6)
        # Blink attenuates gaze to 0 on closed frame
        gaze['eye_thinkcloseeyes_a_L_ctrl'] = [0.0, 1.0]
        norm = eiem_vmd_face.normalize_face_tracks(gaze)
        self.assertGreater(norm['eye_offset_l_L_ctrl'][0], 0.6)
        self.assertAlmostEqual(norm['eye_offset_l_L_ctrl'][1], 0.0, places=5)


if __name__ == '__main__':
    unittest.main()
