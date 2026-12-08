"""Headless Blender 5.2 test for manual facial keyframing and real VMD facial import."""
import importlib
import json
from pathlib import Path
import sys
import unittest

import bpy
from mathutils import Matrix, Quaternion, Vector

BLENDER_DIR = Path(__file__).resolve().parent
REPO_ROOT = BLENDER_DIR.parents[1]
if str(BLENDER_DIR.parent) not in sys.path:
    sys.path.insert(0, str(BLENDER_DIR.parent))

package = importlib.import_module(BLENDER_DIR.name)
package.register()
addon = package.eiem_blender_addon
eiem_animation_ui = importlib.import_module(BLENDER_DIR.name + '.eiem_animation_ui')
eiem_shape_animation = importlib.import_module(BLENDER_DIR.name + '.eiem_shape_animation')
eiem_vmd_face = importlib.import_module(BLENDER_DIR.name + '.eiem_vmd_face')
eiem_vmd_import = importlib.import_module(BLENDER_DIR.name + '.eiem_vmd_import')


def _build_source_armature(avatar_path=None):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    arm_data = bpy.data.armatures.new('EndfieldRig')
    rig = bpy.data.objects.new('EndfieldRig', arm_data)
    bpy.context.scene.collection.objects.link(rig)
    bpy.context.view_layer.objects.active = rig
    rig.select_set(True)
    bpy.ops.object.mode_set(mode='EDIT')
    root = arm_data.edit_bones.new('Bip001_Pelvis')
    root.head = (0, 0, 1)
    root.tail = (0, 0, 1.1)
    head = arm_data.edit_bones.new('Bip001_Head')
    head.parent = root
    head.head = (0, 0, 1.5)
    head.tail = (0, 0, 1.65)
    face_rest = {}
    if avatar_path and Path(avatar_path).is_file():
        avatar = json.loads(Path(avatar_path).read_text(encoding='utf-8-sig'))
        data = avatar['data']
        for name, row in zip(data['allBoneNames'], data['basePoseConfig'], strict=True):
            if name in arm_data.edit_bones:
                continue
            b = arm_data.edit_bones.new(name)
            b.parent = head
            b.head = (0, 0, 1.55)
            b.tail = (0, 0, 1.58)
            face_rest[name] = row
    bpy.ops.object.mode_set(mode='OBJECT')
    for bone in arm_data.bones:
        bone['eiem_skeleton_source'] = True
        bone['eiem_path'] = ('Bip001_Pelvis' if bone.name == 'Bip001_Pelvis'
                             else 'Bip001_Pelvis/Bip001_Head' if bone.name == 'Bip001_Head'
                             else f'Bip001_Pelvis/Bip001_Head/{bone.name}')
        bone['eiem_source_parent'] = ('' if bone.parent is None else bone.parent['eiem_path'])
        bone['eiem_rest_display'] = [bone.matrix_local[r][c] for r in range(4) for c in range(4)]
        if bone.name in face_rest:
            row = face_rest[bone.name]
            p = row['position']
            r = row['rotation']
            s = row['scale']
            q = eiem_vmd_face._maya_rotation((float(r['x']), float(r['y']), float(r['z'])))
            bone['eiem_local_position'] = (float(p['x']), float(p['y']), float(p['z']))
            bone['eiem_local_rotation'] = (q.x, q.y, q.z, q.w)
            bone['eiem_local_scale'] = (float(s['x']), float(s['y']), float(s['z']))
        else:
            bone['eiem_local_position'] = (0.0, 0.0, 0.0)
            bone['eiem_local_rotation'] = (0.0, 0.0, 0.0, 1.0)
            bone['eiem_local_scale'] = (1.0, 1.0, 1.0)
    return rig


class BlenderFaceAuthoringTests(unittest.TestCase):

    def test_manual_face_channels_keyframing_preview_export_and_remove(self):
        avatar = REPO_ROOT / 'bin/local-deployments/20261128-animation-panel/endminf-face.json'
        rig = _build_source_armature(avatar if avatar.is_file() else None)
        # 1. Add symmetric L/R face control pair via operator
        res = bpy.ops.eiem.face_control(operation='ADD', control_name='eye_happy_m_L_ctrl', mirror_pair=True)
        self.assertEqual(res, {'FINISHED'})
        self.assertIn(eiem_vmd_face.CONTROL_PREFIX + 'eye_happy_m_L_ctrl', rig)
        self.assertIn(eiem_vmd_face.CONTROL_PREFIX + 'eye_happy_m_R_ctrl', rig)
        # 2. Keyframe across two frames
        bpy.context.scene.frame_set(1)
        rig[eiem_vmd_face.CONTROL_PREFIX + 'eye_happy_m_L_ctrl'] = 0.0
        rig[eiem_vmd_face.CONTROL_PREFIX + 'eye_happy_m_R_ctrl'] = 0.0
        self.assertEqual(bpy.ops.eiem.face_control(operation='KEYFRAME_ALL'), {'FINISHED'})
        bpy.context.scene.frame_set(15)
        rig[eiem_vmd_face.CONTROL_PREFIX + 'eye_happy_m_L_ctrl'] = 1.0
        rig[eiem_vmd_face.CONTROL_PREFIX + 'eye_happy_m_R_ctrl'] = 0.75
        self.assertEqual(bpy.ops.eiem.face_control(operation='KEYFRAME_ALL'), {'FINISHED'})
        # 3. Reset helper
        self.assertEqual(bpy.ops.eiem.face_control(operation='RESET_ALL'), {'FINISHED'})
        self.assertAlmostEqual(rig[eiem_vmd_face.CONTROL_PREFIX + 'eye_happy_m_L_ctrl'], 0.0)
        # 4. Attach Action to EFF animation group and export faceTracks
        clip = eiem_shape_animation.create_action([rig], new_group=True)
        member = eiem_shape_animation.bone_member_clip(clip.identity, rig)
        self.assertIsNotNone(member)
        fcurves = eiem_shape_animation.face_curves(rig, member)
        self.assertEqual(set(fcurves.keys()), {'eye_happy_m_L_ctrl', 'eye_happy_m_R_ctrl'})
        exported = eiem_shape_animation.export_bone_clips(rig, addon, 'SkelTest')
        self.assertEqual(len(exported), 1)
        self.assertEqual(exported[0]['clock'], 'eff')
        self.assertIn('eye_happy_m_L_ctrl', exported[0]['face_tracks'])
        self.assertAlmostEqual(exported[0]['face_tracks']['eye_happy_m_L_ctrl'][0], 0.0, places=4)
        self.assertAlmostEqual(exported[0]['face_tracks']['eye_happy_m_L_ctrl'][-1], 1.0, places=4)
        self.assertAlmostEqual(exported[0]['face_tracks']['eye_happy_m_R_ctrl'][-1], 0.75, places=4)
        # 5. Preview with Avatar JSON if fixture present
        if avatar.is_file():
            member.face_avatar_path = str(avatar)
            plan = eiem_vmd_face.face_plan(
                str(avatar), fcurves, {b.name: b for b in rig.data.bones},
                addon.unity_transform_matrix_to_blender_basis())
            sampled = eiem_vmd_face.sample_face(fcurves, plan, [1.0, 15.0])
            self.assertGreater(len(sampled), 0)
        # 6. Remove one FACE channel via remove_action_channel(kind='FACE')
        eiem_shape_animation.remove_action_channel(clip.identity, 'FACE', rig.name, 'eye_happy_m_R_ctrl')
        self.assertEqual(set(eiem_shape_animation.face_curves(rig, member).keys()), {'eye_happy_m_L_ctrl'})

    def test_real_vmd_import_into_blender(self):
        corpus = Path(r'G:\lmt\_Sex Motions')
        if not corpus.is_dir():
            self.skipTest(r'Real VMD corpus G:\lmt\_Sex Motions not present')
        avatar = REPO_ROOT / 'bin/local-deployments/20261128-animation-panel/endminf-face.json'
        # Pick a real face-only blink VMD and a rich expression VMD
        blink_vmd = next((p for p in corpus.rglob('*blink*.vmd')), None)
        self.assertIsNotNone(blink_vmd)
        rig = _build_source_armature(avatar if avatar.is_file() else None)
        result = eiem_vmd_import.import_motion(
            bpy.context, eiem_shape_animation, str(blink_vmd),
            avatar_path=str(avatar) if avatar.is_file() else '')
        self.assertGreater(result['face_morphs'], 0)
        member = eiem_shape_animation.bone_member_clip(result['group'], rig)
        fcurves = eiem_shape_animation.face_curves(rig, member)
        self.assertIn('eye_thinkcloseeyes_a_L_ctrl', fcurves)
        self.assertIn('eye_thinkcloseeyes_a_R_ctrl', fcurves)
        exported = eiem_shape_animation.export_bone_clips(rig, addon, 'SkelTest')
        self.assertEqual(len(exported), 1)
        self.assertGreater(len(exported[0]['face_tracks']), 0)
        for ctrl, samples in exported[0]['face_tracks'].items():
            self.assertTrue(all(0.0 <= v <= 1.0 for v in samples), ctrl)
        print('PASS Blender real VMD import:', blink_vmd.name, 'controls=', sorted(fcurves.keys()))


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(BlenderFaceAuthoringTests)
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if res.wasSuccessful() else 1)
