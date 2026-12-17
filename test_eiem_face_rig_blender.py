"""Live Blender 5.2 integration tests for eiem_face_rig + eiem_face_ui + import/export hooks."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

import bpy
from mathutils import Matrix, Vector

BLENDER_DIR = Path(__file__).resolve().parent
REPO_ROOT = BLENDER_DIR.parents[1]
if str(BLENDER_DIR.parent) not in sys.path:
    sys.path.insert(0, str(BLENDER_DIR.parent))

from Blender import eiem_blender_addon as addon
from Blender import eiem_animation_mod
from Blender import eiem_face_rig
from Blender import eiem_face_ui
from Blender import eiem_vmd_face
from Blender import eiem_vmd_retarget


def _build_rig_from_avatar_json(avatar_path: Path, name='TestFaceRig'):
    """Construct a realistic Blender Armature + skinned face Mesh from a real Endfield Avatar JSON."""
    raw = json.loads(avatar_path.read_text(encoding='utf-8-sig'))
    data = raw['data']
    bone_names = data['allBoneNames']
    base_cfg = data['basePoseConfig']
    basis = addon.unity_transform_matrix_to_blender_basis()
    inv_basis = basis.inverted()

    arm = bpy.data.armatures.new(name)
    rig = bpy.data.objects.new(name, arm)
    bpy.context.scene.collection.objects.link(rig)
    rig['eiem_section'] = 'SkeletonTest'
    rig['eiem_author_package'] = str(avatar_path.parent)
    bpy.context.view_layer.objects.active = rig
    rig.select_set(True)
    bpy.ops.object.mode_set(mode='EDIT')
    try:
        head = arm.edit_bones.new('Bip001 Head')
        head.head = Vector((0.0, 0.0, 1.45))
        head.tail = Vector((0.0, 0.0, 1.55))
        head['eiem_path'] = 'Bip001/Bip001 Head'
        head['eiem_skeleton_source'] = True
        for bname, cfg in zip(bone_names, base_cfg):
            pose = eiem_vmd_face._pose(cfg)
            m_unity = eiem_vmd_face._matrix(pose)
            m_bl = basis @ m_unity @ inv_basis
            eb = arm.edit_bones.new(bname)
            eb.head = head.head + m_bl.translation
            eb.tail = eb.head + Vector((0.0, 0.02, 0.0))
            eb.parent = head
            eb['eiem_path'] = f'Bip001/Bip001 Head/{bname}'
            eb['eiem_skeleton_source'] = True
            q = eiem_vmd_face._maya_rotation(pose[1])
            eb['eiem_local_position'] = list(pose[0])
            eb['eiem_local_rotation'] = [q.x, q.y, q.z, q.w]
            eb['eiem_local_scale'] = list(pose[2])
    finally:
        bpy.ops.object.mode_set(mode='OBJECT')

    # Build a small skinned face mesh bound to the first few facial bones + matching blendshapes + face material
    mesh = bpy.data.meshes.new(name + '_FaceMesh')
    verts = [(-0.05, -0.05, 1.48), (0.05, -0.05, 1.48), (0.05, -0.05, 1.55), (-0.05, -0.05, 1.55)]
    mesh.from_pydata(verts, [], [(0, 1, 2, 3)])
    mesh.update()
    mesh_obj = bpy.data.objects.new(name + '_FaceMesh', mesh)
    bpy.context.scene.collection.objects.link(mesh_obj)
    mod = mesh_obj.modifiers.new('EFF Armature', 'ARMATURE')
    mod.object = rig
    for bname in bone_names[:6]:
        vg = mesh_obj.vertex_groups.new(name=bname)
        vg.add([0, 1, 2, 3], 0.25, 'REPLACE')
    # Add corrective blendshapes declared by avatar
    bs_names = data.get('blendShapeNames') or []
    if bs_names:
        mesh_obj.shape_key_add(name='Basis', from_mix=False)
        for bs in bs_names:
            mesh_obj.shape_key_add(name=bs, from_mix=False)

    # Add a face material with a preview ShaderNodeValue labeled `_EmotionBlend`
    mat = bpy.data.materials.new(name + '_FaceMat')
    mat.use_nodes = True
    mat['eiem_float._EmotionBlend'] = '0.0'
    val_node = mat.node_tree.nodes.new('ShaderNodeValue')
    val_node.label = '_EmotionBlend'
    val_node.outputs[0].default_value = 0.0
    mesh.materials.append(mat)
    return rig, mesh_obj, mat, val_node


class FaceRigBlenderIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        addon.register()

    @classmethod
    def tearDownClass(cls):
        addon.unregister()

    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        eiem_face_rig.invalidate_cache(None)

    def test_live_solver_parity_mirror_blendshapes_presets_anim_bake_and_picker(self):
        avatars_dir = REPO_ROOT / 'bin/local-deployments/20261212-vmd-batch/face-all-characters/avatars'
        chen_path = avatars_dir / 'girl__data_facemorph_avatar_chen.json'
        if not chen_path.is_file():
            self.skipTest('Local chen avatar JSON not present')

        rig, mesh_obj, mat, val_node = _build_rig_from_avatar_json(chen_path, name='ChenRig')
        basis = addon.unity_transform_matrix_to_blender_basis()

        # 1) Auto-import via EFFSOURCE/face/ directory layout
        with tempfile.TemporaryDirectory() as tmp:
            face_dir = Path(tmp) / 'face'
            face_dir.mkdir()
            (face_dir / 'avatar.json').write_text(chen_path.read_text(encoding='utf-8-sig'), encoding='utf-8')
            (face_dir / 'presets.json').write_text(json.dumps({
                'format': 'EFF_FACE_PRESETS/1',
                'presets': [
                    {'name': 'pose_smile', 'kind': 'Pose', 'controls': {
                        'eye_happy_l_L_ctrl': 0.8, 'eye_happy_l_R_ctrl': 0.8, 'mouth_happy_m_ctrl': 0.6,
                    }},
                    {'name': 'anim_wink', 'kind': 'Anim', 'duration': 0.5, 'curves': {
                        'eye_thinkcloseeyes_a_L_ctrl': [[0.0, 0.0, 0.0, 0.0], [0.25, 1.0, 0.0, 0.0], [0.5, 0.0, 0.0, 0.0]],
                    }},
                ],
            }), encoding='utf-8')
            res = eiem_face_rig.auto_import_package_face(rig, tmp)
            self.assertTrue(res['avatar'])
            self.assertGreaterEqual(res['bones'], 80)
            self.assertEqual(res['presets'], 2)

        # 2) Verify exact numerical parity with legacy eiem_vmd_face.face_plan / sample_face
        ctrl_key = eiem_face_rig.control_property_key('eye_happy_l_R_ctrl', is_shader=False)
        rig.eiem_face.mirror_lr = False
        rig[ctrl_key] = 0.75
        eiem_face_rig.evaluate_rig(rig, force=True)

        class _ConstCurve:
            def __init__(self, v):
                self._v = v
            def evaluate(self, _f):
                return self._v

        legacy_plan = eiem_vmd_face.face_plan(
            str(chen_path), ['eye_happy_l_R_ctrl'], eiem_vmd_retarget.source_bones(rig), basis
        )
        legacy_samples = eiem_vmd_face.sample_face({'eye_happy_l_R_ctrl': _ConstCurve(0.75)}, legacy_plan, [1.0])
        for bname, [(loc, quat, scl)] in legacy_samples.items():
            expected = Matrix.LocRotScale(loc, quat, scl)
            actual = rig.pose.bones[bname].matrix_basis
            max_diff = max(abs(expected[r][c] - actual[r][c]) for r in range(4) for c in range(4))
            self.assertLess(max_diff, 1e-5, f'Bone {bname} mismatch: {max_diff}')

        # 3) Corrective BlendShape synced on chen mesh!
        bs_val = mesh_obj.data.shape_keys.key_blocks['eye_happy_l_R_ctrl_tx_max'].value
        self.assertAlmostEqual(bs_val, 0.75, places=4)

        # 4) Shader preview Value node synced WITHOUT mutating serialized eiem_float._EmotionBlend!
        sh_key = eiem_face_rig.control_property_key('shader_CharacterNPR_Skin__EmotionBlend', is_shader=True)
        rig[sh_key] = 0.65
        eiem_face_rig.evaluate_rig(rig, force=True)
        self.assertAlmostEqual(val_node.outputs[0].default_value, 0.65, places=4)
        self.assertEqual(mat['eiem_float._EmotionBlend'], '0.0')  # export baseline untouched!

        # 5) Mirror L/R auto-sync on single-sided interactive edit
        eiem_face_rig.reset_rig_face(rig)
        rig.eiem_face.mirror_lr = True
        left_key = eiem_face_rig.control_property_key('eye_thinkcloseeyes_a_L_ctrl', is_shader=False)
        right_key = eiem_face_rig.control_property_key('eye_thinkcloseeyes_a_R_ctrl', is_shader=False)
        rig[left_key] = 0.9
        eiem_face_rig.evaluate_rig(rig, force=False, allow_mirror=True)
        self.assertAlmostEqual(float(rig[right_key]), 0.9, places=5)

        # 6) Preset application (Replace + part mask + strength) & custom preset save
        presets = eiem_face_rig.load_presets_from_rig(rig)
        smile = next(p for p in presets if p['name'] == 'pose_smile')
        eiem_face_rig.apply_preset_to_rig(rig, smile, strength=0.5, mode='REPLACE', part_filter='MOUTH')
        self.assertAlmostEqual(float(rig[eiem_face_rig.control_property_key('mouth_happy_m_ctrl')]), 0.3, places=5)
        self.assertAlmostEqual(float(rig[left_key]), 0.9, places=5)  # eyes untouched when part_filter='MOUTH'

        custom = eiem_face_rig.capture_current_as_preset(rig, 'MyCustom')
        eiem_face_rig.merge_presets_to_rig(rig, [custom])
        self.assertTrue(any(p['name'] == 'MyCustom' and p['custom'] for p in eiem_face_rig.load_presets_from_rig(rig)))

        # 7) Export valid EFF INI [Rule]
        ini = eiem_face_rig.export_face_rule_ini(rig, rule_id='Smile', scope='global', mode='override', character='chen')
        self.assertIn('target = game.character.face', ini)
        self.assertIn('do = target.face.mouth_happy_m_ctrl = 0.3000', ini)
        self.assertNotIn('shader_', ini)  # shader controls excluded from Format 3 / Rule target.face

        # 8) Load Anim preset onto rig FCurves -> frame_set updates face bones WITHOUT mirroring asymmetric wink!
        wink = next(p for p in presets if p['name'] == 'anim_wink')
        bpy.context.scene.render.fps = 30
        action, created, sf, ef = eiem_face_rig.load_anim_preset_to_action(rig, wink, start_frame=1, assign=True)
        self.assertEqual(created, 1)
        eiem_face_rig.reset_rig_face(rig)
        bpy.context.scene.frame_set(round(1 + 0.25 * 30))  # peak of wink
        self.assertGreater(float(rig[left_key]), 0.9)
        self.assertLess(float(rig[right_key]), 0.05)  # asymmetric wink preserved!

        # 9) Bake facial FCurves -> Pose Bone Action
        baked_act, baked_bones = eiem_face_rig.bake_face_curves_to_bone_action(rig, sf, ef)
        self.assertGreater(baked_bones, 0)
        self.assertIsNotNone(baked_act)

        # 10) Bake current facial pose -> Mesh Shape Key
        eiem_face_rig.apply_preset_to_rig(rig, smile, strength=1.0, mode='REPLACE')
        sk = eiem_face_rig.bake_current_pose_to_shapekey(rig, mesh_obj, 'Baked_Smile')
        self.assertEqual(sk.name, 'Baked_Smile')
        basis_pts = [v.co.copy() for v in mesh_obj.data.shape_keys.key_blocks['Basis'].data]
        baked_pts = [v.co.copy() for v in sk.data]
        max_disp = max((a - b).length for a, b in zip(basis_pts, baked_pts))
        self.assertGreater(max_disp, 1e-4, 'Baked shape key should reflect deformed facial vertices')

        # 11) 3D Viewport Face Picker Rig: zero drivers on game rig, drives controls live, ignored by export!
        picker = eiem_face_rig.create_face_picker_rig(rig)
        self.assertIs(rig.eiem_face.picker_rig, picker)
        self.assertFalse(rig.animation_data and rig.animation_data.drivers)
        eiem_face_rig.reset_rig_face(rig)
        rig.eiem_face.mirror_lr = False
        picker.pose.bones['PK_Mouth_Open'].location = Vector((0.0, -0.04, 0.0))  # mouth_a_normal_ctrl = 1.0
        eiem_face_rig.evaluate_rig(rig, force=True)
        self.assertAlmostEqual(float(rig[eiem_face_rig.control_property_key('mouth_a_normal_ctrl')]), 1.0, places=4)
        # Animation mod selection ignores picker rig cleanly
        self.assertIsNone(eiem_animation_mod.selection(bpy.context, addon, selected=[picker], active=picker))
        # Package entry type ignores picker rig cleanly
        self.assertIsNone(addon._package_entry_type(picker))
        # Picker is parented to rig and follows front-view anatomical L/R orientation (+X = L, -X = R)
        self.assertIs(picker.parent, rig)
        self.assertGreater(picker.data.bones['PK_Brow_L'].head_local.x, 0.0)
        self.assertLess(picker.data.bones['PK_Brow_R'].head_local.x, 0.0)
        # Animated picker evaluates on the exact same frame without 1-frame lag
        picker.pose.bones['PK_Mouth_Open'].location = Vector((0.0, 0.0, 0.0))
        picker.pose.bones['PK_Mouth_Open'].keyframe_insert(data_path='location', frame=1)
        picker.pose.bones['PK_Mouth_Open'].location = Vector((0.0, -0.04, 0.0))
        picker.pose.bones['PK_Mouth_Open'].keyframe_insert(data_path='location', frame=10)
        eiem_face_rig.reset_rig_face(rig)
        bpy.context.scene.frame_set(1)
        self.assertAlmostEqual(float(rig[eiem_face_rig.control_property_key('mouth_a_normal_ctrl')]), 0.0, places=4)
        bpy.context.scene.frame_set(10)
        self.assertAlmostEqual(float(rig[eiem_face_rig.control_property_key('mouth_a_normal_ctrl')]), 1.0, places=3)
        # Bake picker animation to facial FCurves
        baked_ctrl_cnt = eiem_face_rig.bake_picker_to_controls(rig, 1, 10)
        self.assertGreaterEqual(baked_ctrl_cnt, 1)
        self.assertTrue(eiem_face_rig.remove_face_picker_rig(rig))
        self.assertIsNone(rig.eiem_face.picker_rig)

    def test_require_match_isolated_shapekey_bake_and_ui_safety(self):
        avatars_dir = REPO_ROOT / 'bin/local-deployments/20261212-vmd-batch/face-all-characters/avatars'
        chen_path = avatars_dir / 'girl__data_facemorph_avatar_chen.json'
        if not chen_path.is_file():
            self.skipTest('Local chen avatar JSON not present')

        # 1) Weapon/prop rig with 0 matching face bones is rejected when require_match=True
        wpn_arm = bpy.data.armatures.new('WeaponRig')
        wpn_rig = bpy.data.objects.new('WeaponRig', wpn_arm)
        bpy.context.scene.collection.objects.link(wpn_rig)
        bpy.context.view_layer.objects.active = wpn_rig
        wpn_rig.select_set(True)
        bpy.ops.object.mode_set(mode='EDIT')
        try:
            eb = wpn_arm.edit_bones.new('wpn_root')
            eb.head = Vector((0, 0, 0))
            eb.tail = Vector((0, 0, 0.2))
        finally:
            bpy.ops.object.mode_set(mode='OBJECT')
        doc, _ = eiem_face_rig.load_avatar_file(chen_path)
        with self.assertRaises(ValueError):
            eiem_face_rig.bind_avatar_to_rig(wpn_rig, doc, require_match=True)
        self.assertFalse(eiem_face_rig.has_avatar(wpn_rig))

        # 2) Isolated ShapeKey baking ignores unrelated body pose & unrelated active shape keys
        rig, mesh_obj, _, _ = _build_rig_from_avatar_json(chen_path, name='IsoRig')
        eiem_face_rig.bind_avatar_to_rig(rig, doc, require_match=True)
        # Add an unrelated active shape key + move head bone
        unrelated = mesh_obj.shape_key_add(name='Unrelated_Offset', from_mix=False)
        for v in unrelated.data:
            v.co.z += 0.5
        unrelated.value = 1.0
        rig.pose.bones['Bip001 Head'].location = Vector((0.0, 0.0, 1.0))
        rig.pose.bones['Bip001 Head'].rotation_euler = (0.3, 0.2, 0.1)
        # Bake with neutral facial controls -> should match Basis (ignoring both head pose and Unrelated_Offset!)
        eiem_face_rig.reset_rig_face(rig)
        neutral_sk = eiem_face_rig.bake_current_pose_to_shapekey(rig, mesh_obj, 'Neutral_Iso')
        basis_pts = [v.co.copy() for v in mesh_obj.data.shape_keys.key_blocks['Basis'].data]
        neutral_pts = [v.co.copy() for v in neutral_sk.data]
        max_err = max((a - b).length for a, b in zip(basis_pts, neutral_pts))
        self.assertLess(max_err, 1e-4, f'Isolated bake leaked body pose or unrelated shape key: {max_err}')
        # Verify unrelated shape key and head pose were cleanly restored
        self.assertAlmostEqual(unrelated.value, 1.0, places=5)
        self.assertAlmostEqual(rig.pose.bones['Bip001 Head'].location.z, 1.0, places=5)

        # 3) UI EnumProperty callback tolerates context=None without raising
        items = eiem_face_ui._face_mesh_items(None, None)
        self.assertTrue(len(items) >= 1)


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(FaceRigBlenderIntegrationTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
