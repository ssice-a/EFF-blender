"""Pure-Python / NumPy unit tests for eiem_face_rig (parsers, exact Maya math, BlendShapes, Shader, Hermite)."""
import json
import math
from pathlib import Path
import sys
import time
import unittest

import numpy as np

BLENDER_DIR = Path(__file__).resolve().parent
REPO_ROOT = BLENDER_DIR.parents[1]
if str(BLENDER_DIR) not in sys.path:
    sys.path.insert(0, str(BLENDER_DIR))

import eiem_face_rig
import eiem_vmd_face


def _ref_maya_matrix(pos, rot_deg, scale):
    """Independent reference implementation of Qz(-rz) * Qy(-ry) * Qx(+rx) TRS."""
    rx, ry, rz = [math.radians(a) for a in rot_deg]
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(-ry), math.sin(-ry)
    cz, sz = math.cos(-rz), math.sin(-rz)
    Rx = np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]], dtype=np.float64)
    Ry = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]], dtype=np.float64)
    Rz = np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]], dtype=np.float64)
    R = Rz @ Ry @ Rx
    M = np.eye(4, dtype=np.float64)
    M[:3, :3] = R @ np.diag(scale)
    M[:3, 3] = pos
    return M


def _synthetic_avatar():
    """Minimal raw Unity SkeletalMorphAvatarDataSO JSON covering bones, blendshapes, shader, and empty ctrl."""
    return {
        'm_Name': 'data_facemorph_avatar_test',
        'data': {
            'allBoneNames': ['eyeRtJoint', 'eyeRt01Joint', 'mouth_up_jnt'],
            'basePoseConfig': [
                {'boneID': 0, 'boneNameHash': 100, 'position': {'x': 0.03, 'y': 0.05, 'z': 0.07},
                 'rotation': {'x': 5.0, 'y': -10.0, 'z': 15.0}, 'scale': {'x': 1.0, 'y': 1.0, 'z': 1.0}},
                {'boneID': 1, 'boneNameHash': 101, 'position': {'x': 0.03, 'y': 0.06, 'z': 0.08},
                 'rotation': {'x': 0.0, 'y': 0.0, 'z': 0.0}, 'scale': {'x': 1.0, 'y': 1.0, 'z': 1.0}},
                {'boneID': 2, 'boneNameHash': 102, 'position': {'x': 0.0, 'y': -0.02, 'z': 0.08},
                 'rotation': {'x': -2.0, 'y': 4.0, 'z': -6.0}, 'scale': {'x': 1.0, 'y': 1.0, 'z': 1.0}},
            ],
            'blendShapeNames': ['bs_eye_close_R'],
            'morphMappingNames': [
                'eye_thinkcloseeyes_a_R_ctrl',
                'eye_offset_u_R_ctrl',
                'mouth_a_normal_ctrl',
                'mouth_empty_ctrl',
                'shader_CharacterNPR_Skin__EmotionBlend',
                'shader_CharacterNPR_Skin__EmotionIndex',
            ],
            'morphMappingCfgs': [{'rid': 1}, {'rid': 2}, {'rid': 3}, {'rid': 4}, {'rid': 5}, {'rid': 6}],
        },
        'references': {
            'RefIds': [
                {'rid': 1, 'data': {
                    'partType': 1,
                    'bones': [
                        {'boneID': 1, 'boneNameHash': 101,
                         'position': {'x': 0.0, 'y': -0.01, 'z': 0.002},
                         'rotation': {'x': 20.0, 'y': -5.0, 'z': 3.0},
                         'scale': {'x': 0.0, 'y': 0.0, 'z': 0.0}},
                    ],
                    'blendShapes': [{'blendShapeID': 0, 'maxWeight': 0.8}],
                }},
                {'rid': 2, 'data': {
                    'partType': 1,
                    'bones': [
                        {'boneID': 0, 'boneNameHash': 100,
                         'position': {'x': 0.0, 'y': 0.002, 'z': 0.0},
                         'rotation': {'x': -7.0, 'y': 0.0, 'z': 0.0},
                         'scale': {'x': 0.0, 'y': 0.0, 'z': 0.0}},
                    ],
                    'blendShapes': [],
                }},
                {'rid': 3, 'data': {
                    'partType': 16,
                    'bones': [
                        {'boneID': 2, 'boneNameHash': 102,
                         'position': {'x': 0.0, 'y': -0.015, 'z': -0.003},
                         'rotation': {'x': 12.0, 'y': 3.0, 'z': -4.0},
                         'scale': {'x': 0.05, 'y': -0.05, 'z': 0.0}},
                    ],
                    'blendShapes': [],
                }},
                {'rid': 4, 'data': {'partType': 16, 'bones': [], 'blendShapes': []}},
                {'rid': 5, 'data': {'partType': 32, 'bones': [], 'blendShapes': [], 'shaderParam': {'rid': 50}}},
                {'rid': 6, 'data': {'partType': 32, 'bones': [], 'blendShapes': [], 'shaderParam': {'rid': 60}}},
                {'rid': 50, 'data': {'_paramName': '_EmotionBlend', '_rendererMask': -1, 'defaultValue': 0.0, 'blendMode': 0}},
                {'rid': 60, 'data': {'_paramName': '_EmotionIndex', '_rendererMask': -1, 'defaultValue': 0.0, 'blendMode': 0}},
            ]
        },
    }


class FaceRigPureTests(unittest.TestCase):
    def test_parse_and_exact_maya_matrix_parity(self):
        doc = eiem_face_rig.parse_avatar_document(_synthetic_avatar(), source_label='test.json')
        self.assertEqual(doc['format'], eiem_face_rig.AVATAR_FORMAT)
        self.assertEqual(len(doc['bones']), 3)
        self.assertEqual(doc['blendshapes'], ['bs_eye_close_R'])
        ctrl_by_name = {c['name']: c for c in doc['controls']}
        self.assertTrue(ctrl_by_name['eye_thinkcloseeyes_a_R_ctrl']['active'])
        self.assertFalse(ctrl_by_name['mouth_empty_ctrl']['active'])
        self.assertTrue(ctrl_by_name['shader_CharacterNPR_Skin__EmotionBlend']['shader'])
        self.assertEqual(ctrl_by_name['shader_CharacterNPR_Skin__EmotionBlend']['group'], 'SHADER')
        self.assertEqual(ctrl_by_name['shader_CharacterNPR_Skin__EmotionBlend']['shader_param']['name'], '_EmotionBlend')
        # Shader control must NOT pass eiem_vmd_face.valid_control_name (so Format 3 faceTracks stays clean)
        self.assertFalse(eiem_vmd_face.valid_control_name('shader_CharacterNPR_Skin__EmotionBlend'))

        compiled = eiem_face_rig.CompiledAvatar(doc)
        # 1) Neutral weights -> exact identity
        mats0, bs0, sh0 = compiled.evaluate({})
        np.testing.assert_allclose(mats0, np.broadcast_to(np.eye(4), (3, 4, 4)), atol=1e-12)
        self.assertEqual(bs0['bs_eye_close_R'], 0.0)
        self.assertEqual(sh0['_EmotionBlend'], 0.0)

        # 2) Combined weights -> exact match with independent reference Maya matrix
        weights = {
            'eye_thinkcloseeyes_a_R_ctrl': 0.75,
            'eye_offset_u_R_ctrl': 0.5,
            'mouth_a_normal_ctrl': 0.6,
            'shader_CharacterNPR_Skin__EmotionBlend': 0.8,
            'shader_CharacterNPR_Skin__EmotionIndex': 3.0,  # unclamped > 1.0!
        }
        mats, bs, sh = compiled.evaluate(weights)
        B = eiem_face_rig.UNITY_TO_BLENDER_BASIS_NP
        B_inv = np.linalg.inv(B)
        # Check bone 0 (eyeRtJoint): base + 0.5 * eye_offset_u
        m0_base = _ref_maya_matrix([0.03, 0.05, 0.07], [5.0, -10.0, 15.0], [1.0, 1.0, 1.0])
        m0_tgt = _ref_maya_matrix([0.03, 0.051, 0.07], [1.5, -10.0, 15.0], [1.0, 1.0, 1.0])
        expected0 = B @ np.linalg.inv(m0_base) @ m0_tgt @ B_inv
        np.testing.assert_allclose(mats[0], expected0, atol=1e-10)

        # Check bone 2 (mouth_up_jnt): base + 0.6 * mouth_a
        m2_base = _ref_maya_matrix([0.0, -0.02, 0.08], [-2.0, 4.0, -6.0], [1.0, 1.0, 1.0])
        m2_tgt = _ref_maya_matrix([0.0, -0.029, 0.0782], [5.2, 5.8, -8.4], [1.03, 0.97, 1.0])
        expected2 = B @ np.linalg.inv(m2_base) @ m2_tgt @ B_inv
        np.testing.assert_allclose(mats[2], expected2, atol=1e-10)

        # BlendShape and Shader checks
        self.assertAlmostEqual(bs['bs_eye_close_R'], 0.75 * 0.8, places=6)
        self.assertAlmostEqual(sh['_EmotionBlend'], 0.8, places=6)
        self.assertAlmostEqual(sh['_EmotionIndex'], 3.0, places=6)

        # 3) exclude_eye_bones zeroes eyeRtJoint (bone 0) while preserving eyeRt01Joint (eyelid, bone 1) & mouth (bone 2)
        mats_no_eye, _, _ = compiled.evaluate(weights, exclude_eye_bones=True)
        np.testing.assert_allclose(mats_no_eye[0], np.eye(4), atol=1e-12)
        np.testing.assert_allclose(mats_no_eye[1], mats[1], atol=1e-12)
        np.testing.assert_allclose(mats_no_eye[2], mats[2], atol=1e-12)

    def test_preset_parsers_and_unity_hermite_curve(self):
        raw_pose = {
            'm_Name': 'pose_happy_01',
            '_pose': {
                '_eyeValueL': [{'_ctrlName': 'eye_happy_m_L_ctrl', '_value': 0.9}],
                '_eyeValueR': [{'_ctrlName': 'eye_happy_m_R_ctrl', '_value': 0.9}],
                '_mouthValue': [{'_ctrlName': 'mouth_happy_m_ctrl', '_value': 0.75}],
            },
        }
        raw_emotion = {
            'm_Name': 'emo_sad',
            '_blinkInterval': 4.0,
            '_pose': {
                '_browValueL': [{'_ctrlName': 'brow_sad_m_L_ctrl', '_value': 1.0}],
            },
        }
        raw_anim = {
            'm_Name': 'anim_blink',
            '_duration': 0.4,
            '_eyeCurveL': [{
                '_ctrlName': 'eye_thinkcloseeyes_a_L_ctrl',
                '_curve': {'m_Curve': [
                    {'time': 0.0, 'value': 0.0, 'inSlope': 0.0, 'outSlope': 0.0},
                    {'time': 0.2, 'value': 1.0, 'inSlope': 0.0, 'outSlope': 0.0},
                    {'time': 0.4, 'value': 0.0, 'inSlope': 0.0, 'outSlope': 0.0},
                ]},
            }],
        }
        parsed = eiem_face_rig.parse_presets_document([raw_pose, raw_emotion, raw_anim])
        self.assertEqual([p['kind'] for p in parsed], ['Pose', 'Emotion', 'Anim'])
        self.assertAlmostEqual(parsed[0]['controls']['eye_happy_m_L_ctrl'], 0.9)
        self.assertAlmostEqual(parsed[1]['controls']['brow_sad_m_L_ctrl'], 1.0)
        keys = parsed[2]['curves']['eye_thinkcloseeyes_a_L_ctrl']
        self.assertAlmostEqual(eiem_face_rig.evaluate_unity_curve(keys, 0.0), 0.0)
        self.assertAlmostEqual(eiem_face_rig.evaluate_unity_curve(keys, 0.1), 0.5)  # smoothstep midpoint
        self.assertAlmostEqual(eiem_face_rig.evaluate_unity_curve(keys, 0.2), 1.0)
        self.assertAlmostEqual(eiem_face_rig.evaluate_unity_curve(keys, 0.3), 0.5)
        self.assertAlmostEqual(eiem_face_rig.evaluate_unity_curve(keys, 0.4), 0.0)

        # Round-trip compressed storage
        blob = eiem_face_rig.encode_payload(parsed)
        self.assertEqual(eiem_face_rig.decode_payload(blob), parsed)

    def test_real_endfield_avatars_performance_and_blendshapes(self):
        avatars_dir = REPO_ROOT / 'bin/local-deployments/20261212-vmd-batch/face-all-characters/avatars'
        chen_path = avatars_dir / 'girl__data_facemorph_avatar_chen.json'
        endminf_path = avatars_dir / 'girl__data_facemorph_avatar_endminf.json'
        if not chen_path.is_file() or not endminf_path.is_file():
            self.skipTest('Local Endfield Avatar fixtures not present')

        # Chen has real corrective blendshapes!
        chen_doc, _ = eiem_face_rig.load_avatar_file(chen_path)
        chen = eiem_face_rig.CompiledAvatar(chen_doc)
        self.assertGreaterEqual(len(chen.bone_names), 80)
        self.assertGreaterEqual(len(chen.bs_names), 4)
        _, bs, _ = chen.evaluate({'eye_happy_l_R_ctrl': 1.0})
        self.assertGreater(bs.get('eye_happy_l_R_ctrl_tx_max', 0.0), 0.5)

        # Endminf compressed size & evaluation speed (< 2 ms per eval)
        end_doc, _ = eiem_face_rig.load_avatar_file(endminf_path)
        compressed = eiem_face_rig.encode_payload(end_doc)
        self.assertLess(len(compressed), 120_000)  # compact portable payload
        end = eiem_face_rig.CompiledAvatar(end_doc)
        w = {
            'eye_happy_m_L_ctrl': 0.8,
            'eye_happy_m_R_ctrl': 0.8,
            'brow_happy_m_L_ctrl': 0.5,
            'brow_happy_m_R_ctrl': 0.5,
            'mouth_a_normal_ctrl': 0.7,
            'mouth_happy_m_ctrl': 0.3,
            'shader_CharacterNPR_Skin__EmotionBlend': 0.6,
        }
        # Warmup + timing
        end.evaluate(w)
        t0 = time.perf_counter()
        for _ in range(100):
            end.evaluate(w)
        avg_ms = (time.perf_counter() - t0) * 1000.0 / 100.0
        self.assertLess(avg_ms, 2.5, f'Vectorized facial evaluation too slow: {avg_ms:.3f} ms')

    def test_vector4_shader_default_non_unit_scale_stepped_curve_and_ini_guard(self):
        # 1) Vector4 shaderParam.defaultValue (as in generic__data_facemorph_avatar_car.json) & non-unit base scale
        raw = _synthetic_avatar()
        raw['data']['basePoseConfig'][2]['scale'] = {'x': 1.25, 'y': 0.8, 'z': 1.5}
        raw['references']['RefIds'][-1]['data']['defaultValue'] = {'x': 0.25, 'y': 0.5, 'z': 0.75, 'w': 1.0}
        # Add a second channel driving vectorIndex=1 of the same Vector4 shader param
        raw['data']['morphMappingNames'].append('shader_CharacterNPR_Skin__EmotionIndex_y')
        raw['data']['morphMappingCfgs'].append({'rid': 7})
        raw['references']['RefIds'].append(
            {'rid': 7, 'data': {'partType': 32, 'bones': [], 'blendShapes': [], 'vectorIndex': 1, 'shaderParam': {'rid': 60}}}
        )
        doc = eiem_face_rig.parse_avatar_document(raw, source_label='vec4_scale.json')
        compiled = eiem_face_rig.CompiledAvatar(doc)
        mats0, _, sh0 = compiled.evaluate({})
        np.testing.assert_allclose(mats0, np.broadcast_to(np.eye(4), (3, 4, 4)), atol=1e-12)
        self.assertEqual(sh0['_EmotionIndex'], (0.25, 0.5, 0.0, 0.0))

        # Non-unit base scale preserves exact Maya matrix parity (unscaled local delta relative to scaled rest)
        mats, _, sh = compiled.evaluate({
            'mouth_a_normal_ctrl': 0.5,
            'shader_CharacterNPR_Skin__EmotionIndex': 2.0,
        })
        self.assertTrue(np.all(np.isfinite(mats[2])))
        col_norms = np.linalg.norm(mats[2, :3, :3], axis=0)
        self.assertAlmostEqual(sorted(col_norms)[0], 0.775 / 0.8, places=5)
        self.assertAlmostEqual(sorted(col_norms)[-1], 1.275 / 1.25, places=5)
        self.assertEqual(sh['_EmotionIndex'], (2.0, 0.5, 0.0, 0.0))

        # Real car.json Vector4 fixture if present
        avatars_dir = REPO_ROOT / 'bin/local-deployments/20261212-vmd-batch/face-all-characters/avatars'
        car_path = avatars_dir / 'generic__data_facemorph_avatar_car.json'
        if car_path.is_file():
            car_doc, _ = eiem_face_rig.load_avatar_file(car_path)
            car_compiled = eiem_face_rig.CompiledAvatar(car_doc)
            _, _, car_sh = car_compiled.evaluate({})
            self.assertGreater(len(car_sh), 0)

        # 2) Stepped Unity curve ("Infinity" / None slope) and unsorted keyframes
        raw_step = {
            'm_Name': 'anim_step',
            '_duration': 1.0,
            '_mouthCurve': [{
                '_ctrlName': 'mouth_a_normal_ctrl',
                '_curve': {'m_Curve': [
                    {'time': 1.0, 'value': 1.0, 'inSlope': 'Infinity', 'outSlope': 'Infinity'},
                    {'time': 0.0, 'value': 0.2, 'inSlope': 0.0, 'outSlope': 'Infinity'},
                ]},
            }],
        }
        step_presets = eiem_face_rig.parse_presets_document([raw_step])
        step_keys = step_presets[0]['curves']['mouth_a_normal_ctrl']
        self.assertEqual([k[0] for k in step_keys], [0.0, 1.0])
        self.assertAlmostEqual(eiem_face_rig.evaluate_unity_curve(step_keys, 0.5), 0.2, places=6)
        self.assertAlmostEqual(eiem_face_rig.evaluate_unity_curve(step_keys, 1.0), 1.0, places=6)

        # 3) INI rule injection rejection, rule_id sanitization & >128 rule cap
        class _FakeRig(dict):
            type = 'ARMATURE'
            data = None
        fake_rig = _FakeRig()
        fake_rig[eiem_face_rig.control_property_key('mouth_a_normal_ctrl')] = 0.5
        sanitized = eiem_face_rig.export_face_rule_ini(fake_rig, rule_id='Bad]Rule\n[Injected')
        self.assertIn('[RuleBad_Rule__Injected_1]', sanitized)
        self.assertNotIn('[Injected]', sanitized)
        with self.assertRaises(ValueError):
            eiem_face_rig.export_face_rule_ini(fake_rig, rule_id='Ok', character='bad char\n')
        with self.assertRaises(ValueError):
            eiem_face_rig.export_face_rule_ini(fake_rig, rule_id='Ok', condition='x == 1\n[Evil]')
        many_rig = _FakeRig()
        for idx in range(135):
            many_rig[eiem_face_rig.control_property_key(f'mouth_test_{idx:03d}_ctrl')] = 0.01 * (idx + 1)
        with self.assertRaises(ValueError):
            eiem_face_rig.export_face_rule_ini(many_rig, rule_id='CapTest')


if __name__ == '__main__':
    unittest.main()
