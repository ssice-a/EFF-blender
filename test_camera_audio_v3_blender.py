"""Headless Blender 5.2 integration test for Stage 1 VMD camera import, hard-cut export, audio & Format 3 v3."""
import ctypes
import importlib
import math
from pathlib import Path
import struct
import sys
import tempfile
import types

import bpy
from mathutils import Vector

BLENDER_DIR = Path(__file__).resolve().parent
TOOLS_DIR = BLENDER_DIR.parent
REPO_ROOT = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

CORE_NAME = '_eff_canonical_nativepack'
if CORE_NAME not in sys.modules:
    core = types.ModuleType(CORE_NAME)
    core.__path__ = [str(TOOLS_DIR / 'nativepack')]
    sys.modules[CORE_NAME] = core

from Blender import eiem_blender_addon as addon, eiem_vmd_import, eiem_vmd_retarget
author_format3 = importlib.import_module(CORE_NAME + '.author_format3')


def _make_vmd_motion(bone_frames):
    out = bytearray()
    out.extend(b'Vocaloid Motion Data 0002'.ljust(30, b'\0'))
    out.extend('TestModel'.encode('cp932').ljust(20, b'\0'))
    out.extend(struct.pack('<I', len(bone_frames)))
    rec = struct.Struct('<15sI3f4f64s')
    interp = bytes([20, 20, 107, 107] * 16)
    for name, frame, pos, quat in bone_frames:
        out.extend(rec.pack(name.encode('cp932').ljust(15, b'\0'), frame, *pos, *quat, interp))
    out.extend(struct.pack('<I', 0))  # morphs
    out.extend(struct.pack('<I', 0))  # camera
    out.extend(struct.pack('<I', 0))  # light
    out.extend(struct.pack('<I', 0))  # shadow
    out.extend(struct.pack('<I', 0))  # ik
    return bytes(out)


def _create_test_armature(name, scale):
    arm_data = bpy.data.armatures.new(name + '_Data')
    arm_obj = bpy.data.objects.new(name, arm_data)
    bpy.context.collection.objects.link(arm_obj)
    bpy.context.view_layer.objects.active = arm_obj
    bpy.ops.object.mode_set(mode='EDIT')
    eb = arm_data.edit_bones

    def add_bone(bname, head, tail, parent=None):
        b = eb.new(bname)
        b.head = Vector(head) * scale
        b.tail = Vector(tail) * scale
        if parent is not None:
            b.parent = parent
        return b

    root = add_bone('Bip001', (0, 0, 0.85), (0, 0, 0.90))
    pelvis = add_bone('Bip001_Pelvis', (0, 0, 0.85), (0, 0, 0.95), root)
    spine = add_bone('Bip001_Spine', (0, 0, 0.95), (0, 0, 1.15), pelvis)
    spine2 = add_bone('Bip001_Spine2', (0, 0, 1.15), (0, 0, 1.35), spine)
    neck = add_bone('Bip001_Neck', (0, 0, 1.35), (0, 0, 1.43), spine2)
    add_bone('Bip001_Head', (0, 0, 1.43), (0, 0, 1.60), neck)
    for tag, sx in (('L', 1.0), ('R', -1.0)):
        clav = add_bone(f'Bip001_{tag}_Clavicle', (sx * 0.04, 0, 1.33), (sx * 0.14, 0, 1.31), spine2)
        uarm = add_bone(f'Bip001_{tag}_UpperArm', (sx * 0.14, 0, 1.31), (sx * 0.38, 0, 1.18), clav)
        farm = add_bone(f'Bip001_{tag}_Forearm', (sx * 0.38, 0, 1.18), (sx * 0.60, 0, 1.05), uarm)
        add_bone(f'Bip001_{tag}_Hand', (sx * 0.60, 0, 1.05), (sx * 0.68, 0, 1.02), farm)
        thigh = add_bone(f'Bip001_{tag}_Thigh', (sx * 0.09, 0, 0.82), (sx * 0.09, 0, 0.44), pelvis)
        calf = add_bone(f'Bip001_{tag}_Calf', (sx * 0.09, 0, 0.44), (sx * 0.09, 0, 0.08), thigh)
        foot = add_bone(f'Bip001_{tag}_Foot', (sx * 0.09, 0, 0.08), (sx * 0.09, -0.10, 0.02), calf)
        add_bone(f'Bip001_{tag}_Toe0', (sx * 0.09, -0.10, 0.02), (sx * 0.09, -0.16, 0.02), foot)
    bpy.ops.object.mode_set(mode='OBJECT')
    for b in arm_data.bones:
        parts = [b.name]
        p = b.parent
        while p is not None:
            parts.append(p.name)
            p = p.parent
        b['eiem_path'] = '/'.join(reversed(parts))
    for pb in arm_obj.pose.bones:
        pb.rotation_mode = 'QUATERNION'
    return arm_obj


def _make_vmd_camera(frames):
    out = bytearray()
    out.extend(b'Vocaloid Motion Data 0002'.ljust(30, b'\0'))
    out.extend('カメラ・照明'.encode('cp932').ljust(20, b'\0'))
    out.extend(struct.pack('<I', 0))
    out.extend(struct.pack('<I', 0))
    out.extend(struct.pack('<I', len(frames)))
    rec = struct.Struct('<If3f3f24sIB')
    for frame, dist, pos, rot, interp, fov, ortho in frames:
        out.extend(rec.pack(frame, dist, *pos, *rot, interp, fov, int(ortho)))
    out.extend(struct.pack('<I', 0))
    out.extend(struct.pack('<I', 0))
    out.extend(struct.pack('<I', 0))
    return bytes(out)


def _make_wav_bytes(sample_rate=48000, frames=4800):
    data_bytes = frames * 4
    header = struct.pack('<4sI4s4sIHHIIHH4sI',
                         b'RIFF', 4 + 24 + 8 + data_bytes, b'WAVE',
                         b'fmt ', 16, 1, 2, sample_rate, sample_rate * 4, 4, 16,
                         b'data', data_bytes)
    return header + (b'\x00\x00\x00\x00' * frames)


def main():
    addon.register()
    try:
        bpy.ops.wm.read_factory_settings(use_empty=True)
        scene = bpy.context.scene
        scene.render.fps = 30
        scene.render.fps_base = 1.0

        # Verify operator and new property registration.
        assert hasattr(bpy.ops.eiem, 'import_vmd_camera'), 'eiem.import_vmd_camera not registered'
        linear = bytes([20, 107, 20, 107] * 6)
        vmd_bytes = _make_vmd_camera([
            # Default MMD camera: target (0, 10, 0), dist -30, rot (0,0,0), fov 30 -> eye at Blender (0, -2.4, 0.8)
            (0, -30.0, (0.0, 10.0, 0.0), (0.0, 0.0, 0.0), linear, 30, False),
            (5, -30.0, (0.0, 10.0, 0.0), (0.0, 0.0, 0.0), linear, 30, False),
            # Hard cut from frame 5 -> frame 6 to FOV 60 at target (0, 15, 0), dist -50
            (6, -50.0, (0.0, 15.0, 0.0), (0.0, math.pi, 0.0), linear, 60, False),
            (10, -50.0, (0.0, 15.0, 0.0), (0.0, math.pi, 0.0), linear, 60, False),
        ])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vmd_path = tmp_path / 'cut_camera.vmd'
            vmd_path.write_bytes(vmd_bytes)
            wav_path = tmp_path / 'voice.wav'
            wav_path.write_bytes(_make_wav_bytes())

            res = eiem_vmd_import.import_camera(
                bpy.context, addon.shape_animation, str(vmd_path),
                factor=0.08, rate=30, space='stage', height_ref=1.6)
            cam_obj = res['camera']
            assert cam_obj.type == 'CAMERA'
            assert res['cuts'] == 1, f"expected 1 cut, got {res['cuts']}"

            # Verify Blender eye at frame 1 (VMD frame 0): (0, -30*0.08, 10*0.08) = (0, -2.4, 0.8)
            scene.frame_set(1)
            bpy.context.view_layer.update()
            expected_eye = Vector((0.0, -2.4, 0.8))
            assert (cam_obj.location - expected_eye).length < 1e-4, f'unexpected eye {cam_obj.location}'
            assert abs(math.degrees(cam_obj.data.angle_y) - 30.0) < 0.05, f'unexpected fov {math.degrees(cam_obj.data.angle_y)}'

            # Verify CONSTANT interpolation specifically at cut keyframe (index 5 = VMD frame 5 -> 6).
            member = addon.shape_animation.bone_member_clip(res['group'], cam_obj)
            obj_curves = addon.shape_animation.curves(member.action, member.slot_handle, 'OBJECT')
            loc_y = next(c for c in obj_curves if c.data_path == 'location' and c.array_index == 1)
            assert loc_y.keyframe_points[5].interpolation == 'CONSTANT', 'cut keyframe not CONSTANT'
            assert loc_y.keyframe_points[0].interpolation == 'LINEAR', 'smooth keyframe not LINEAR'

            # Verify preview start/stop cleans up properly.
            addon.shape_animation.start_preview(bpy.context, member)
            addon.shape_animation.stop_preview(bpy.context)

            # Attach audio and export camera + audio into Format 3 v3 directory.
            member.audio_path = str(wav_path)
            member.audio_mute_bgm = True
            member.audio_master = True

            cam_exports = addon.shape_animation.export_camera_clips(cam_obj, addon)
            assert len(cam_exports) == 1
            exported = cam_exports[0]
            # Check frame 0 Unity pose: Blender eye (0, -2.4, 0.8) -> Unity (0, 0.8, +2.4) looking -Z!
            tr0 = exported['transforms'][0]
            assert abs(tr0[0] - 0.0) < 1e-3 and abs(tr0[1] - 0.8) < 1e-3 and abs(tr0[2] - 2.4) < 1e-3, f'Unity pos mismatch: {tr0[:3]}'
            assert abs(exported['fovs'][0] - 30.0) < 0.1
            assert abs(exported['fovs'][-1] - 60.0) < 0.1
            assert exported['cuts'] == [5], f"expected cut at sample index 5, got {exported['cuts']}"

            audio_exports = addon.shape_animation.collect_audio_tracks([cam_obj])
            assert len(audio_exports) == 1 and audio_exports[0]['bind_clip'] == exported['id']

            dll = REPO_ROOT / 'bin/author-assets/eff_author_assets_format3.dll'
            mod_dir = tmp_path / 'exported_cam_mod'
            mod_dir.mkdir()
            written = author_format3.write_format3_directory(
                mod_dir, 'BlenderCamTest', [], {}, [], [], [], [], [],
                mod_type='logic',
                camera_animations=cam_exports,
                audio_tracks=audio_exports,
                animation_library=dll if dll.is_file() else None,
            )
            assert written['_ini']['Mod']['script_version'] == '3'
            author_format3.read_format3_directory(mod_dir, native_library=dll if dll.is_file() else None)
            if dll.is_file():
                lib = ctypes.CDLL(str(dll))
                fn = lib.EFF_AuthorAssets_ValidateManifestW
                fn.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t]
                fn.restype = ctypes.c_int
                ini_bytes = (mod_dir / 'mod.ini').read_bytes()
                buf = ctypes.create_string_buffer(65536)
                status = fn(str(mod_dir), ctypes.c_char_p(ini_bytes), len(ini_bytes), buf, len(buf))
                assert status == 0, f'C++ validate failed: {buf.value.decode("utf-8", errors="replace")}'

            # Stage 3-4 Blender tests: operator registration, multi-rig batch retarget with anti-clipping
            # compensation, and partial-bone overlay action extraction!
            assert hasattr(bpy.ops.eiem, 'batch_retarget_vmd'), 'eiem.batch_retarget_vmd not registered'
            assert hasattr(bpy.ops.eiem, 'extract_overlay_action'), 'eiem.extract_overlay_action not registered'
            rig_girl = _create_test_armature('Rig_Girl', 1.0)
            rig_loli = _create_test_armature('Rig_Loli', 0.80)
            motion_vmd = tmp_path / 'duet_motion.vmd'
            motion_vmd.write_bytes(_make_vmd_motion([
                ('センター', 0, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)),
                ('センター', 10, (0.0, -2.0, 0.0), (0.0, 0.0, 0.0, 1.0)),
                ('左腕', 0, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)),
                ('左腕', 10, (0.0, 0.0, 0.0), (0.0, 0.0, 0.2588, 0.9659)),
                ('右腕', 0, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)),
                ('右腕', 10, (0.0, 0.0, 0.0), (0.0, 0.0, -0.2588, 0.9659)),
                ('上半身', 0, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)),
                ('上半身', 10, (0.0, 0.0, 0.0), (0.0872, 0.0, 0.0, 0.9962)),
            ]))
            comp_zero = eiem_vmd_retarget.RetargetCompensation()
            comp_fix = eiem_vmd_retarget.RetargetCompensation(
                arm_abduct_deg=12.0, clavicle_spread_deg=4.0, hip_z_offset=0.05, foot_ground_clamp=True)
            base_res = eiem_vmd_import.batch_retarget_vmd(
                bpy.context, addon.shape_animation, str(motion_vmd), [rig_girl, rig_loli],
                rate=30, compensation=comp_zero)
            assert len(base_res) == 2, f'expected 2 retargeted rigs, got {len(base_res)}'
            fix_res = eiem_vmd_import.batch_retarget_vmd(
                bpy.context, addon.shape_animation, str(motion_vmd), [rig_girl],
                rate=30, compensation=comp_fix)
            base_action = base_res[0]['action']
            edited_action = fix_res[0]['action']
            # Extract minimal partial-bone overlay action between base and compensated edited action.
            ov = eiem_vmd_import.extract_overlay_action(
                base_action, edited_action, rig_girl, rot_threshold_deg=1.0, pos_threshold=0.005)
            ov_bones = set(ov['bones'])
            assert 'Bip001_L_UpperArm' in ov_bones and 'Bip001_R_UpperArm' in ov_bones, f'missing arm overlay bones: {ov_bones}'
            assert 'Bip001' in ov_bones, f'missing hip_z_offset root bone in overlay: {ov_bones}'
            assert 'Bip001_Spine' not in ov_bones, f'untouched Spine leaked into overlay: {ov_bones}'

            # Stage 6 Blender test: one-click VMD Dance import wizard + lossless camera.curve=1 + y_only export!
            assert hasattr(bpy.ops.eiem, 'import_vmd_dance'), 'eiem.import_vmd_dance not registered'
            dance_res = eiem_vmd_import.import_vmd_dance(
                bpy.context, addon.shape_animation, str(motion_vmd), [rig_girl, rig_loli],
                camera_filepath=str(vmd_path), audio_filepath=str(wav_path), rate=30)
            assert len(dance_res['groups']) == 2
            assert dance_res['camera'] is not None and dance_res['camera']['use_vmd_curve'] is True
            assert dance_res['camera']['height_scale_mode'] == 'y_only'
            assert abs(dance_res['camera']['height_ref'] - 1.2204) < 1e-4, f"unexpected auto height_ref: {dance_res['camera']['height_ref']}"
            assert dance_res['audio'] == str(wav_path.resolve())
            assert any('未指定源 PMX' in w for w in dance_res['warnings']), f'expected missing PMX warning, got {dance_res["warnings"]}'

            dance_cam_obj = dance_res['camera']['camera']
            curve_exports = addon.shape_animation.export_camera_clips(dance_cam_obj, addon)
            assert len(curve_exports) == 1
            ce = curve_exports[0]
            assert 'curve' in ce and len(ce['curve']['keys']) == 4
            assert ce['height_scale_mode'] == 'y_only'
            assert abs(ce['height_ref'] - 1.2204) < 1e-4

            curve_mod_dir = tmp_path / 'exported_curve_dance_mod'
            curve_mod_dir.mkdir()
            written_curve = author_format3.write_format3_directory(
                curve_mod_dir, 'BlenderDanceCurveTest', [], {}, [], [], [], [], [],
                mod_type='logic',
                camera_animations=curve_exports,
                animation_library=dll if dll.is_file() else None,
            )
            cam_sec = next(v for k, v in written_curve['_ini'].items() if k.startswith('Animation'))
            assert cam_sec.get('camera.curve') == '1'
            assert cam_sec.get('camera.height_scale_mode') == 'y_only'
            assert abs(float(cam_sec.get('camera.height_ref', '0')) - 1.2204) < 1e-4
            if dll.is_file():
                ini_bytes2 = (curve_mod_dir / 'mod.ini').read_bytes()
                buf2 = ctypes.create_string_buffer(65536)
                status2 = fn(str(curve_mod_dir), ctypes.c_char_p(ini_bytes2), len(ini_bytes2), buf2, len(buf2))
                assert status2 == 0, f'C++ validate curve failed: {buf2.value.decode("utf-8", errors="replace")}'
        print('PASS test_camera_audio_v3_blender: Stages 1-6 VMD camera curve, one-click dance, batch retarget & overlay')
    finally:
        addon.unregister()


if __name__ == '__main__':
    main()
