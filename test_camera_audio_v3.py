"""Unit tests for Stage 1 VMD camera parsing and Format 3 script_version=3 camera/audio/dropdown."""
import ctypes
import importlib
import math
from pathlib import Path
import struct
import sys
import tempfile
import types
import unittest

BLENDER_DIR = Path(__file__).resolve().parent
TOOLS_DIR = BLENDER_DIR.parent
REPO_ROOT = TOOLS_DIR.parent
if str(BLENDER_DIR) not in sys.path:
    sys.path.insert(0, str(BLENDER_DIR))

CORE_NAME = '_eff_canonical_nativepack'
if CORE_NAME not in sys.modules:
    core = types.ModuleType(CORE_NAME)
    core.__path__ = [str(TOOLS_DIR / 'nativepack')]
    sys.modules[CORE_NAME] = core

import eiem_vmd
author_format3 = importlib.import_module(CORE_NAME + '.author_format3')
control_program = importlib.import_module(CORE_NAME + '.control_program')


def _make_vmd_camera(frames):
    """Build a valid VMD 0002 binary containing only camera frames.

    Each row is (frame, distance, (px, py, pz), (rx, ry, rz), interp24, fov_deg, ortho).
    """
    out = bytearray()
    out.extend(b'Vocaloid Motion Data 0002'.ljust(30, b'\0'))
    out.extend('カメラ・照明'.encode('cp932').ljust(20, b'\0'))
    out.extend(struct.pack('<I', 0))  # 0 bones
    out.extend(struct.pack('<I', 0))  # 0 morphs
    out.extend(struct.pack('<I', len(frames)))
    rec = struct.Struct('<If3f3f24sIB')
    for frame, dist, pos, rot, interp, fov, ortho in frames:
        out.extend(rec.pack(frame, dist, *pos, *rot, interp, fov, int(ortho)))
    out.extend(struct.pack('<I', 0))  # 0 lights
    out.extend(struct.pack('<I', 0))  # 0 shadows
    out.extend(struct.pack('<I', 0))  # 0 IK
    return bytes(out)


def _make_wav_bytes(sample_rate=48000, frames=4800):
    data_bytes = frames * 2 * 2
    riff_size = 4 + 24 + 8 + data_bytes
    header = struct.pack('<4sI4s4sIHHIIHH4sI',
                         b'RIFF', riff_size, b'WAVE',
                         b'fmt ', 16, 1, 2, sample_rate, sample_rate * 4, 4, 16,
                         b'data', data_bytes)
    pcm = bytearray()
    for i in range(frames):
        val = int(round(math.sin(2.0 * math.pi * 440.0 * i / sample_rate) * 16000))
        pcm.extend(struct.pack('<hh', val, val))
    return header + bytes(pcm)


def _author_dll():
    candidate = REPO_ROOT / 'bin/author-assets/eff_author_assets_format3.dll'
    if not candidate.is_file():
        return None
    return candidate


def _validate_manifest_cpp(root: Path, dll_path: Path):
    dll = ctypes.CDLL(str(dll_path))
    fn = dll.EFF_AuthorAssets_ValidateManifestW
    fn.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t]
    fn.restype = ctypes.c_int
    ini_bytes = (root / 'mod.ini').read_bytes()
    buf = ctypes.create_string_buffer(65536)
    status = fn(str(root), ctypes.c_char_p(ini_bytes), len(ini_bytes), buf, len(buf))
    return status, buf.value.decode('utf-8', errors='replace')


class CameraAudioV3Tests(unittest.TestCase):
    def test_vmd_camera_parse_bezier_and_cuts(self):
        linear_interp = bytes([20, 107, 20, 107] * 6)
        ease_interp = bytes([64, 64, 0, 127] * 6)
        vmd_bytes = _make_vmd_camera([
            (0, -45.0, (0.0, 10.0, 0.0), (0.0, 0.0, 0.0), linear_interp, 30, False),
            (10, -30.0, (1.0, 12.0, 2.0), (-0.2, 0.5, 0.0), ease_interp, 45, False),
            (11, -15.0, (5.0, 14.0, -3.0), (0.1, -1.2, 0.05), linear_interp, 60, False),
            (20, -20.0, (5.0, 14.0, -3.0), (0.1, -1.2, 0.05), linear_interp, 50, False),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            vmd_path = Path(tmp) / 'cam.vmd'
            vmd_path.write_bytes(vmd_bytes)
            motion = eiem_vmd.read(vmd_path)
            self.assertNotIn('相机', motion.ignored)
            self.assertIsNotNone(motion.camera)
            self.assertEqual(motion.camera.frames, (0, 10, 11, 20))
            self.assertEqual(eiem_vmd.camera_cuts(motion.camera), (10,))
            # Linear bezier returns phase unchanged; ease-in/out curve stays monotonic in [0, 1].
            self.assertAlmostEqual(eiem_vmd.camera_bezier(linear_interp, 0, 0.25), 0.25, places=4)
            eased = eiem_vmd.camera_bezier(ease_interp, 3, 0.5)
            self.assertTrue(0.0 < eased < 1.0)

    def test_vmd_camera_rejects_invalid_fov(self):
        bad_bytes = _make_vmd_camera([
            (0, -45.0, (0.0, 10.0, 0.0), (0.0, 0.0, 0.0), bytes([20, 107, 20, 107] * 6), 0, False),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            vmd_path = Path(tmp) / 'bad_cam.vmd'
            vmd_path.write_bytes(bad_bytes)
            with self.assertRaises(ValueError):
                eiem_vmd.read(vmd_path)

    def test_format3_v3_camera_audio_dropdown_roundtrip_and_cpp_validate(self):
        dll = _author_dll()
        if dll is None:
            self.skipTest('eff_author_assets_format3.dll not built')
        self.assertGreaterEqual(control_program.script_version(dll), 3)

        cam_clip = dict(
            id='DanceCam',
            label='Dance Camera',
            duration=2.0,
            speed=1.0,
            loop=False,
            autoplay=False,
            sample_rate=2,
            transforms=[
                (0.0, 1.2, 3.0, 0.0, 1.0, 0.0, 0.0, 1.0, 1.0, 1.0),
                (1.0, 1.2, 3.0, 0.0, 1.0, 0.0, 0.0, 1.0, 1.0, 1.0),
                (5.0, 2.0, -4.0, 0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 1.0),
                (6.0, 2.0, -4.0, 0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 1.0),
            ],
            fovs=[35.0, 35.0, 55.0, 55.0],
            nears=[0.05, 0.05, 0.2, 0.2],
            space='stage',
            height_ref=1.6,
            cuts=[1],
        )
        control_src = (
            '[ParameterGroup]\n'
            'variable=$group\n'
            'type=int\n'
            'default=0\n'
            'min=0\n'
            'max=2\n'
            'public=true\n\n'
            '[UIGroupSelect]\n'
            'type=dropdown\n'
            'variable=$group\n'
            'label=Select Action\n'
            'options=Idle|DanceA|DanceB\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wav_src = tmp_path / 'song.wav'
            wav_src.write_bytes(_make_wav_bytes())
            out_dir = tmp_path / 'mod_v3'
            out_dir.mkdir()
            audio = dict(
                id='AudioDanceCam',
                sourcePath=str(wav_src),
                label='Dance BGM',
                duration=2.0,
                volume=0.85,
                offset=0.0,
                loop=False,
                autoplay=False,
                mute_game_bgm=True,
                bind_clip='DanceCam',
                master=True,
            )
            written = author_format3.write_format3_directory(
                out_dir, 'Stage1Demo', [], {}, [], [], [], [], [],
                mod_type='logic',
                camera_animations=[cam_clip],
                audio_tracks=[audio],
                control_program_source=control_src,
                animation_library=dll,
                script_version=3,
            )
            ini = written['_ini']
            self.assertEqual(ini['Mod']['script_version'], '3')
            self.assertEqual(ini['AnimationDanceCam']['camera.space'], 'stage')
            self.assertEqual(ini['AnimationDanceCam']['camera.cuts'], '1')
            self.assertEqual(ini['Timeline_DanceCam']['master'], 'AudioDanceCam')
            self.assertIn('ResourceAudioDanceCam', ini)
            self.assertEqual(ini['ResourceAudioDanceCam']['type'], 'audio')

            # Validate via Python Format 3 validator (full decode + ACL round-trip!).
            validated = author_format3.read_format3_directory(out_dir, native_library=dll)
            self.assertEqual(validated['modId'], 'Stage1Demo')
            controls = author_format3.read_controls_ini(out_dir, ini, native_library=dll)
            self.assertIn('DanceCam', controls['animations'])
            self.assertEqual(controls['animations']['DanceCam']['camera']['cuts'], [1])
            self.assertIn('AudioDanceCam', controls['audio'])

            # Validate via C++ EFF_AuthorAssets_ValidateManifestW!
            status, msg = _validate_manifest_cpp(out_dir, dll)
            self.assertEqual(status, 0, f'C++ manifest validation failed: {msg}')

            # Verify script_version=2 rejects v3 syntax in C++ validator.
            bad_ini = (out_dir / 'mod.ini').read_text(encoding='utf-8').replace('script_version=3', 'script_version=2')
            (out_dir / 'mod.ini').write_text(bad_ini, encoding='utf-8')
            bad_status, _ = _validate_manifest_cpp(out_dir, dll)
            self.assertNotEqual(bad_status, 0)

    def test_stage2_rig_profile_variant_timeline_bar_roundtrip(self):
        dll = _author_dll()
        if dll is None:
            self.skipTest('eff_author_assets_format3.dll not built')

        def make_cam(clip_id, fov):
            return dict(
                id=clip_id, label=clip_id, duration=2.0, speed=1.0,
                loop=False, autoplay=False, sample_rate=2,
                transforms=[
                    (0.0, 1.2, 3.0, 0.0, 1.0, 0.0, 0.0, 1.0, 1.0, 1.0),
                    (1.0, 1.2, 3.0, 0.0, 1.0, 0.0, 0.0, 1.0, 1.0, 1.0),
                ],
                fovs=[fov, fov], nears=None, space='stage', height_ref=1.6, cuts=[],
            )

        control_src = (
            '[RigProfileMale]\nwhen=actor.author_id == "AuthorMale" || actor.height >= 1.72\npriority=30\n\n'
            '[RigProfileLoli]\nwhen=actor.height > 0 && actor.height < 1.38\npriority=20\n\n'
            '[RigProfileLady]\nwhen=actor.height >= 1.58\npriority=20\n\n'
            '[RigProfileGirl]\nwhen=true\npriority=10\n\n'
            '[VariantAct1Cam]\ndefault=CamGirl\nprofile.loli=CamLoli\nprofile.lady=CamLady\n\n'
            '[TimelineAct1]\nlabel=Act 1\nclips=VariantAct1Cam,AudioAct1\nmaster=AudioAct1\nloop=0\n\n'
            '[ParameterScene]\nvariable=$scene\ntype=int\ndefault=0\nmin=0\nmax=1\npublic=true\n\n'
            '[RuleSwitchScene]\non=parameter.changed($scene)\ndo=\n'
            '    if event.new == 0\n        play TimelineAct1\n    else\n        stop TimelineAct1\n    endif\n\n'
            '[UIGroup]\ntype=group\nlabel=Director\nexpanded=true\n\n'
            '[UISceneDrop]\nparent=UIGroup\ntype=dropdown\nlabel=Scene\nvariable=$scene\noptions=Act 1|Stop\norder=1\n\n'
            '[UITimelineBar]\nparent=UIGroup\ntype=timeline_bar\ntimeline=TimelineAct1\nshow_profile=true\nshow_speed=true\norder=2\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wav_src = tmp_path / 'act1.wav'
            wav_src.write_bytes(_make_wav_bytes())
            out_dir = tmp_path / 'mod_stage2'
            out_dir.mkdir()
            audio = dict(
                id='AudioAct1', sourcePath=str(wav_src), label='Act 1 BGM',
                duration=2.0, volume=0.9, offset=0.0, loop=False, autoplay=False,
                mute_game_bgm=True, bind_clip='', master=True,
            )
            written = author_format3.write_format3_directory(
                out_dir, 'Stage2Demo', [], {}, [], [], [], [], [],
                mod_type='logic',
                camera_animations=[make_cam('CamGirl', 35.0), make_cam('CamLoli', 45.0), make_cam('CamLady', 55.0)],
                audio_tracks=[audio],
                control_program_source=control_src,
                animation_library=dll,
                script_version=3,
            )
            validated = author_format3.read_format3_directory(out_dir, native_library=dll)
            self.assertEqual(validated['modId'], 'Stage2Demo')
            described = control_program.describe((out_dir / 'mod.ini').read_text(encoding='utf-8'), dll)
            self.assertEqual([r['name'] for r in described['rig_profiles']], ['Male', 'Loli', 'Lady', 'Girl'])
            self.assertEqual(len(described['variants']), 1)
            self.assertEqual(described['variants'][0]['profiles']['loli'], 'CamLoli')
            status, msg = _validate_manifest_cpp(out_dir, dll)
            self.assertEqual(status, 0, f'C++ Stage 2 manifest validation failed: {msg}')

    def test_stage345_multi_actor_contact_ik_and_prefab_roundtrip(self):
        dll = _author_dll()
        if dll is None:
            self.skipTest('eff_author_assets_format3.dll not built')

        def make_cam(clip_id, fov, space='stage'):
            return dict(
                id=clip_id, label=clip_id, duration=2.0, speed=1.0,
                loop=False, autoplay=False, sample_rate=2,
                transforms=[
                    (0.0, 1.2, 3.0, 0.0, 1.0, 0.0, 0.0, 1.0, 1.0, 1.0),
                    (1.0, 1.2, 3.0, 0.0, 1.0, 0.0, 0.0, 1.0, 1.0, 1.0),
                ],
                fovs=[fov, fov], nears=None, space=space, height_ref=1.55, cuts=[],
            )

        import importlib.util
        bone_spec = importlib.util.spec_from_file_location(
            'eiem_bone_codec_v3_test', Path(__file__).with_name('eiem_bone_animation.py'))
        bone_codec = importlib.util.module_from_spec(bone_spec)
        bone_spec.loader.exec_module(bone_codec)
        skeleton = dict(
            id='stage_rig',
            data=bone_codec.encode_skeleton([
                ('Bip001', -1, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0), (1.0, 1.0, 1.0)),
                ('Bip001/Bip001_Pelvis', 0, (0.0, 0.85, 0.0), (0.0, 0.0, 0.0, 1.0), (1.0, 1.0, 1.0)),
            ]),
        )

        def make_bone_anim(clip_id, y0, y1):
            return dict(
                id=clip_id, label=clip_id, skeleton='stage_rig',
                duration=2.0, speed=1.0, loop=False, autoplay=False,
                data=bone_codec.encode_animation({
                    'id': clip_id, 'skeleton': 'stage_rig', 'duration': 2.0,
                    'sample_rate': 2, 'loop': False,
                    'tracks': [{'path': 'Bip001/Bip001_Pelvis', 'samples': [
                        (0.0, y0, 0.0, 0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 1.0),
                        (0.0, y1, 0.0, 0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 1.0),
                    ]}],
                }),
            )

        control_src = (
            '[RigProfileMale]\nwhen=actor.author_id == "Male" || actor.height >= 1.72\npriority=30\n\n'
            '[RigProfileLoli]\nwhen=actor.height > 0 && actor.height < 1.38\npriority=20\n\n'
            '[RigProfileLady]\nwhen=actor.height >= 1.58\npriority=20\n\n'
            '[RigProfileGirl]\nwhen=true\npriority=10\n\n'
            '[ResourceActorMale]\ntype=actor-prefab\npath=assets/male.ab\n\n'
            '[ActorPrefabMale]\nlabel=Custom Male\nbundle=ResourceActorMale\nasset=MaleRig\n\n'
            '[ActorSlotA]\nlabel=Lead Operator\ndefault=game:chr_0005_chen\nallow_squad=true\nallow_game=true\nallow_author=Male\n'
            'game_prefab.chen=assets/beyond/dynamicassets/gameplay/actors/postmodels/characters/chr_0005_chen_postmodel.prefab\n\n'
            '[ActorSlotB]\nlabel=Partner\ndefault=author:Male\nallow_squad=true\nallow_game=true\nallow_author=Male\noffset=0,0,0.9\nyaw=180\n\n'
            '[StageMain]\nlabel=Main Stage\nanchor=latched\nslots=ActorSlotA,ActorSlotB\n\n'
            '[VariantA]\ndefault=SlotAGirl\nprofile.loli=SlotALoli\n\n'
            '[VariantB]\ndefault=SlotBGirl\nprofile.male=SlotBMale\n\n'
            '[TimelineDuet]\nlabel=Duet\nstage=StageMain\nslot.ActorSlotA=VariantA\nslot.ActorSlotB=VariantB\n'
            'clips=CamDuet,AudioDuet\nmaster=AudioDuet\nloop=0\n\n'
            '[StageRuleLoliMale]\nwhen=ActorSlotA.profile == "Loli" && ActorSlotB.profile == "Male"\n'
            'slot=ActorSlotA\noffset=0,0,-0.1\nyaw=5\nblend=additive\nweight=0.75\npriority=15\n\n'
            '[ContactHoldHand]\nsource_slot=ActorSlotA\neffector=Bip001_R_Hand\n'
            'target_slot=ActorSlotB\ntarget_bone=Bip001_L_Hand\noffset=0,0.02,0\n'
            'pole_offset=0.2,-0.3,-0.2\nweight=1\nwhen=ActorSlotA.active && ActorSlotB.active\n'
            'match_rotation=true\npriority=10\n\n'
            '[ActionStopStage]\nlabel=Stop Stage\npublic=true\ncode=stop StageMain\n\n'
            '[UIRoot]\ntype=group\nlabel=Stage Console\nexpanded=true\n\n'
            '[UIPickA]\nparent=UIRoot\ntype=actor_picker\nlabel=Lead\nslot=ActorSlotA\norder=1\n\n'
            '[UIPickB]\nparent=UIRoot\ntype=actor_picker\nlabel=Partner\nslot=ActorSlotB\norder=2\n\n'
            '[UIStageBar]\nparent=UIRoot\ntype=timeline_bar\nstage=StageMain\nshow_profile=true\nshow_speed=true\norder=3\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wav_src = tmp_path / 'duet.wav'
            wav_src.write_bytes(_make_wav_bytes())
            out_dir = tmp_path / 'mod_stage345'
            (out_dir / 'assets').mkdir(parents=True)
            (out_dir / 'assets' / 'male.ab').write_bytes(b'\x55' * 64)
            audio = dict(
                id='AudioDuet', sourcePath=str(wav_src), label='Duet BGM',
                duration=2.0, volume=1.0, offset=0.0, loop=False, autoplay=False,
                mute_game_bgm=True, bind_clip='', master=True,
            )
            author_format3.write_format3_directory(
                out_dir, 'Stage345Demo', [], {}, [], [], [], [], [],
                mod_type='logic',
                skeletons=[skeleton],
                bone_animations=[
                    make_bone_anim('SlotAGirl', 0.80, 0.85),
                    make_bone_anim('SlotALoli', 0.65, 0.70),
                    make_bone_anim('SlotBGirl', 0.82, 0.87),
                    make_bone_anim('SlotBMale', 1.00, 1.05),
                ],
                camera_animations=[make_cam('CamDuet', 42.0, 'ActorSlotA')],
                audio_tracks=[audio],
                control_program_source=control_src,
                animation_library=dll,
                script_version=3,
            )
            validated = author_format3.read_format3_directory(out_dir, native_library=dll)
            self.assertEqual(validated['modId'], 'Stage345Demo')
            described = control_program.describe((out_dir / 'mod.ini').read_text(encoding='utf-8'), dll)
            self.assertEqual(len(described['stages']), 1)
            self.assertEqual(described['stages'][0]['slots'], ['ActorSlotA', 'ActorSlotB'])
            self.assertEqual(len(described['actor_slots']), 2)
            self.assertEqual(len(described['actor_prefabs']), 1)
            self.assertEqual(described['stage_rules'], 1)
            self.assertEqual(described['contacts'], 1)
            status, msg = _validate_manifest_cpp(out_dir, dll)
            self.assertEqual(status, 0, f'C++ Stage 3/4/5 manifest validation failed: {msg}')


if __name__ == '__main__':
    unittest.main()
