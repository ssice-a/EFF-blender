"""Run in background Blender with --factory-startup --python-exit-code 1."""
from pathlib import Path
import math
import struct
import sys
from tempfile import TemporaryDirectory

import bpy
from mathutils import Quaternion, Vector

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from Blender import eiem_blender_addon as addon, eiem_pmx_skeleton, eiem_vmd, eiem_vmd_import, eiem_vmd_retarget


def make_rig():
    rig = bpy.data.objects.new('Rig', bpy.data.armatures.new('Rig'))
    bpy.context.collection.objects.link(rig)
    bpy.context.view_layer.objects.active = rig
    rig.select_set(True)
    bpy.ops.object.mode_set(mode='EDIT')
    edit = rig.data.edit_bones
    layout = [
        ('Root', None, (0, 0, 0)),
        ('Bip001', 'Root', (0, 0, .9)),
        ('Bip001_Pelvis', 'Bip001', (0, 0, .9)),
        ('Bip001_Spine', 'Bip001_Pelvis', (0, 0, 1)),
        ('Bip001_Spine2', 'Bip001_Spine', (.1, 0, 1.2)),
        ('Bip001_L_Thigh', 'Bip001_Pelvis', (.1, 0, .9)),
        ('Bip001_L_Calf', 'Bip001_L_Thigh', (.1, -.01, .5)),
        ('Bip001_L_Foot', 'Bip001_L_Calf', (.1, 0, .1)),
    ]
    for name, parent, head in layout:
        bone = edit.new(name)
        bone.head = head
        bone.tail = Vector(head) + Vector((0, 0, .1))
        if parent:
            bone.parent = edit[parent]
    bpy.ops.object.mode_set(mode='OBJECT')
    for name, parent, _ in layout:
        bone = rig.data.bones[name]
        bone['eiem_path'] = rig.data.bones[parent]['eiem_path'] + '/' + name if parent else name
    return rig


def write_motion(path):
    quaternion = (0, 0, 0, 1)
    linear = bytes((20,) * 8 + (100,) * 8 + (0,) * 48)
    tracks = [
        ('センター', 0, (0, -3, 0)),
        ('グルーブ', 0, (0, 0, 0)),
        ('グルーブ', 5, (0, 0, 1.5)),
        ('グルーブ', 15, (0, 0, -1.5)),
        ('グルーブ', 30, (0, 0, 0)),
        ('上半身', 0, (0, 0, 0)),
        ('左足IK', 0, (0, 0, 0)),
    ]
    data = bytearray(b'Vocaloid Motion Data 0002'.ljust(30, b'\0'))
    data += b'Fixture'.ljust(20, b'\0')
    data += struct.pack('<I', len(tracks))
    for name, frame, position in tracks:
        data += struct.pack('<15sI7f64s', name.encode('cp932'), frame, *position, *quaternion, linear)
    morphs = [('まばたき', 0, 0), ('まばたき', 30, 1), ('ウィンク', 0, 1), ('ウィンク', 30, 0),
              ('Cloth', 0, .25), ('Cloth', 30, .75)]
    data += struct.pack('<I', len(morphs))
    for name, frame, weight in morphs:
        data += struct.pack('<15sIf', name.encode('cp932'), frame, weight)
    data += struct.pack('<4I', 0, 0, 0, 2)
    for frame, enabled in ((0, True), (24, False)):
        data += struct.pack('<IBI20sB', frame, True, 1, '左足IK'.encode('cp932'), enabled)
    path.write_bytes(data)


# Fractional twist drivers must cross 180 degrees without a 360-degree branch
# change being multiplied into a visible snap on the auxiliary bones.
axis = Vector((0, 1, 0))
for direction in (-1, 1):
    previous = None
    for angle in (170, 175, 179, 181, 185, 190):
        q = Quaternion(axis, math.radians(angle * direction))
        if angle % 2:
            q.negate()
        current = eiem_vmd_retarget._axial_twist_angle(q, axis, previous)
        assert abs(current - math.radians(angle * direction)) < 1e-5
        if previous is not None:
            assert abs(current - previous) < math.radians(6)
        previous = current
    singular = Quaternion((1, 0, 0), math.pi)
    assert eiem_vmd_retarget._axial_twist_angle(singular, axis, previous) == previous

# A valid shallow bend must keep its plane when it crosses 1.5 cm. The contact
# solver used to switch to an unrelated fallback there, snapping the elbow.
for scale in (.001, .01, .1, 1., 10.):
    previous = None
    for bend in (.01499, .015, .01501):
        p0 = Vector((0, 0, 0))
        p1 = Vector((.3, bend, 0)) * scale
        p2 = Vector((.6, 0, 0)) * scale
        target = Vector((.5, 0, 0)) * scale
        result = eiem_vmd_retarget._solve_two_bone_ik_pole(
            p0, p1, p2, target, Quaternion(), Quaternion(), 1., Vector((0, 0, 1)))
        assert result is not None
        upper, lower = result
        elbow = upper @ p1
        wrist = elbow + lower @ (p2 - p1)
        assert (wrist - target).length < 1e-5 * scale
        assert elbow.y > 0 and abs(elbow.z) < 1e-5 * scale, 'Valid bend plane was discarded'
        if previous is not None:
            assert all(a.rotation_difference(b).angle < math.radians(.1)
                       for a, b in zip(previous, result)), 'Contact IK switches elbow plane'
        previous = result

for bend in (0., 1e-9):
    result = eiem_vmd_retarget._solve_two_bone_ik_pole(
        Vector(), Vector((.3, bend, 0)), Vector((.6, 0, 0)), Vector((.5, 0, 0)),
        Quaternion(), Quaternion(), 1., Vector((0, 0, 1)))
    assert result is not None and all(math.isfinite(v) for q in result for v in q)
    assert all(abs(q.magnitude - 1.) < 1e-6 for q in result)

addon.register()
context = bpy.context
context.scene.render.fps = 30
rig = make_rig()
model = addon.shape_animation

# A controller can be driven entirely by its parent, with a custom PMX name.
layout = [('全ての親', -1, (0, 0, 0)), ('左腕', 0, (0, 0, 1)),
          ('左ひじ', 1, (1, 0, 1)), ('左手首', 2, (2, 0, 1)),
          ('IKParent', 0, (0, 0, 0)), ('WristGoal_Custom', 4, (2, 0, 1))]
pmx = eiem_pmx_skeleton
pmx_bones = [pmx.PmxBone(i, name, name, Vector(position), parent, 0, False, False, None, 0.)
             for i, (name, parent, position) in enumerate(layout)]
goal = pmx_bones[5]
goal.flags = 0x20
goal.deform_layer = 1
goal.ik_target = 3
goal.ik_loops = 200
goal.ik_limit_angle = .5
goal.ik_links = (2, 1)
goal.ik_link_specs = (pmx.PmxIkLink(2, False), pmx.PmxIkLink(1, False))
source = pmx.PmxSkeleton('synthetic', 'synthetic', 'synthetic', pmx_bones,
                         {b.name: b.index for b in pmx_bones})
pmx._compute_geometry(source)
linear = bytes((20,) * 8 + (100,) * 8 + (0,) * 48)
parent_track = eiem_vmd.Track((0, 40), (((-.5, 0, .5), (0, 0, 0, 1), linear),) * 2)
motion = eiem_vmd.Motion('fixture', {'IKParent': parent_track}, {},
                         {'WristGoal_Custom': eiem_vmd.Track((0, 15, 20), (False, True, False))}, ())
plan = eiem_vmd_retarget.body_plan(motion, eiem_vmd_retarget.source_bones(rig), True, source_pmx=source)
assert 'IKParent' in plan.used and plan.arm_iks == {'L': 'WristGoal_Custom'}
ctx = pmx.prepare_pmx_motion_context(source, motion)
for frame, enabled in ((14, False), (15, True), (19, True), (20, False)):
    pose = pmx.eval_pmx_pose(source, motion, frame, eiem_vmd.bezier, motion_ctx=ctx)
    error = (pose['左手首'][0] - pose['WristGoal_Custom'][0]).length
    assert (error < .001) if enabled else (error > .5)

with TemporaryDirectory() as directory:
    root = Path(directory)
    name = 'A uniquely named source model'
    header = b'PMX ' + struct.pack('<fB', 2., 8) + bytes((1, 0, 1, 1, 1, 1, 1, 1))
    texts = b''.join(struct.pack('<i', len(text.encode())) + text.encode() for text in (name, ''))
    first = root / 'first.pmx'
    first.write_bytes(header + texts)
    library = pmx.SourceSkeletonLibrary((directory,))
    library.load_path = lambda path: path
    assert library.match(name[:20]) == str(first)
    assert library.match('Unknown', has_arm_ik=True) is None
    (root / 'second.pmx').write_bytes(header + texts)
    assert pmx.SourceSkeletonLibrary((directory,)).match(name) is None
mesh = bpy.data.meshes.new('VMD Shape Fixture')
mesh.from_pydata([(0, 0, 0)], [], [])
mesh['eiem_section'] = 'MeshFixture'
shape_obj = bpy.data.objects.new('VMD Shape Fixture', mesh)
context.collection.objects.link(shape_obj)
shape_obj.modifiers.new('Armature', 'ARMATURE').object = rig
shape_obj.shape_key_add(name='Basis')
shape_key = shape_obj.shape_key_add(name='Cloth')
shape_obj.select_set(True)

# Exercise the bulk rotation fitter on irregular times with the two protected
# samples on either side of an IK switch, against the scalar reference.
frames = [i * .4 for i in range(96)]
frames[47] = frames[48] - .01
rotations = [Quaternion((.2, .3, .7), math.sin(frame / 7) * .8) for frame in frames]
fit = eiem_vmd_import._sparse_indices
error = eiem_vmd_import._quaternion_error
tolerance = math.radians(.1)
actual = fit(frames, rotations, error, tolerance, (47, 48))
expected = fit(frames, rotations, lambda *args: error(*args), tolerance, (47, 48))
assert actual == expected and {47, 48} <= set(actual)

with TemporaryDirectory() as directory:
    path = Path(directory) / 'stance.vmd'
    write_motion(path)
    assert bpy.ops.eiem.import_vmd('EXEC_DEFAULT', filepath=str(path), sample_rate='30',
                                  use_shape_keys=True) == {'FINISHED'}
    clip = model.active_clip(context)
    assert not context.scene.eiem_shortcut_commands
    switch = addon.create_switch_group('VMD Switch', 'F7', [shape_obj])
    assert bpy.ops.eiem.shortcut_command(kind='ANIMATION', target=clip.identity) == {'FINISHED'}
    command, = context.scene.eiem_shortcut_commands
    assert command.group == switch and command.target == clip.identity
    clip = model.bone_member_clip(clip.identity, rig)
    assert clip.game_clock
    shape_clip = model.member_clip(clip.identity, shape_obj)
    assert shape_clip.action == clip.action and shape_clip.slot_handle != clip.slot_handle
    shape_curve = model.shape_curves(shape_obj, shape_clip)[shape_key.name]
    assert shape_curve.evaluate(1) == .25 and shape_curve.evaluate(31) == .75
    source = model.curves(clip.action, clip.slot_handle, 'OBJECT')
    root = rig.pose.bones['Bip001'].path_from_id('location')
    root_curves = [curve for curve in source if curve.data_path == root]
    assert len(root_curves) == 3 and all(len(curve.keyframe_points) == 4 for curve in root_curves)
    left = next(curve for curve in source if 'eye_thinkcloseeyes_a_L_ctrl' in curve.data_path)
    assert [tuple(point.co) for point in left.keyframe_points] == [(1, 1), (16, .5), (31, 1)]
    model.start_preview(context, clip)
    try:
        pose = rig.pose.bones
        preview = rig.animation_data
        preview_curves = model.curves(preview.action, preview.action_slot.handle, 'OBJECT')
        leg_path = pose['Bip001_L_Foot'].path_from_id('rotation_quaternion')
        leg = next(curve for curve in preview_curves if curve.data_path == leg_path)
        assert any(abs(point.co.x - 24.99) < 1e-5 for point in leg.keyframe_points)

        def heads(frame):
            context.scene.frame_set(frame)
            context.view_layer.update()
            return {bone.name: bone.head.copy() for bone in pose}

        first, moved_forward, moved, ik_off = (heads(frame) for frame in (1, 6, 16, 25))
        scale = eiem_vmd_retarget.distance_scale(eiem_vmd_retarget.source_bones(rig))
        assert abs(moved['Bip001'].y - first['Bip001'].y + 1.5 * scale) < 1e-4
        assert (moved['Bip001_L_Foot'] - first['Bip001_L_Foot']).length < 1e-4
        assert (moved_forward['Bip001_L_Foot'] - first['Bip001_L_Foot']).length < 1e-4
        for positions in (first, moved_forward, moved):
            hip, knee, ankle = (positions['Bip001_L_' + joint] for joint in ('Thigh', 'Calf', 'Foot'))
            axis = (ankle - hip).normalized()
            bend = knee - hip
            assert (bend - axis * bend.dot(axis)).y < -.05, 'The planted knee bends backward'
        assert ik_off['Bip001_L_Foot'].z < first['Bip001_L_Foot'].z - .2
        spine = (first['Bip001_Spine2'] - first['Bip001_Spine']).normalized()
        assert spine.dot(Vector((0, .044, .999)).normalized()) > .99999
    finally:
        model.stop_preview(context)
print('EFF_VMD_RETARGET_OK')
