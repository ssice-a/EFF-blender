"""Real Blender switch authoring/planning test in a caller's temp folder.
Native publication and format 2 are covered by the native export/INI tests."""
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import bpy
import bmesh

addon_path, output = map(Path, sys.argv[sys.argv.index("--") + 1:])
addon_dir = addon_path.resolve().parent
sys.path.insert(0, str(addon_dir.parent))
addon = importlib.import_module(addon_dir.name + ".eiem_blender_addon")
addon.register()
assert hasattr(bpy.types, "VIEW3D_PT_eiem_switches")
bpy.ops.object.select_all(action="SELECT")
bpy.ops.object.delete(use_global=False)

mesh = bpy.data.meshes.new("Source")
verts = [(x + dx, dy, 0) for x in (0, 2, 4, 6)
         for dx, dy in ((0, 0), (0.8, 0), (0, 0.8))]
mesh.from_pydata(verts, [], [(i, i + 1, i + 2) for i in range(0, 12, 3)])
mesh["eiem_section"] = "MeshSource"
mesh["eiem_asset"] = "SourceAsset"
mesh["eiem_source"] = "assets/test/source.asset"
mesh["eiem_coordinate_space"] = "unity-y-up-left-handed"
obj = bpy.data.objects.new("Always", mesh)
bpy.context.scene.collection.objects.link(obj)
obj["eiem_render_section"] = "RenderSource"
obj["eiem_render_asset"] = "SourceAsset"
obj["eiem_author_package"] = str(output / "offline")
obj["eiem_original_material_sections_json"] = json.dumps({"0": "MaterialBase"})
material = addon.load_material(Path(), "MaterialBase", {
    "source": "assets/test/base.mat", "name": "Base", "float.Value": "0"})
mesh.materials.append(material)
arm = addon.make_armature("SkeletonSharedRig", {
    "coordinate": "unity-y-up-left-handed",
    "nodes": [('', -1, (0,0,0), (0,0,0,1), (1,1,1))] +
             [(name, 0, (0,0,-i), (0,0,0,1), (1,1,1))
              for i,name in enumerate(('Root','Tip','Unused'))]}, bpy.context.scene.collection)
for name in ("Root", "Tip", "Unused"):
    obj.vertex_groups.new(name=name)
obj.vertex_groups[0].add(list(range(6)), 1.0, "REPLACE")
obj.vertex_groups[1].add(list(range(6, 12)), 1.0, "REPLACE")
obj.modifiers.new("Skin", "ARMATURE").object = arm
obj["eiem_bone_palette_json"] = "[1,2,3]"
obj["eiem_bindposes_json"] = json.dumps([[int(r == c) for r in range(4) for c in range(4)]] * 3)
obj["eiem_bone_hashes_json"] = "[10,20,30]"
obj["eiem_bone_paths_json"] = '["Root","Tip","Unused"]'

def separate(source, minimum, maximum, name):
    bpy.ops.object.select_all(action="DESELECT")
    source.select_set(True)
    bpy.context.view_layer.objects.active = source
    before = set(bpy.data.objects)
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="DESELECT")
    edit = bmesh.from_edit_mesh(source.data)
    for v in edit.verts:
        v.select_set(minimum <= v.co.x <= maximum)
    edit.select_flush_mode()
    bmesh.update_edit_mesh(source.data)
    bpy.ops.mesh.separate(type="SELECTED")
    bpy.ops.object.mode_set(mode="OBJECT")
    part, = set(bpy.data.objects) - before
    part.name = name
    return part

top = separate(obj, 2, 5, "Top")
accessory = separate(obj, 6, 7, "Accessory")
assert [len(o.data.polygons) for o in (obj, top, accessory)] == [1, 2, 1]
for part in (top, accessory):
    assert part.data["eiem_section"] == "MeshSource"
    assert part["eiem_bone_palette_json"] == "[1,2,3]"
    assert [g.name for g in part.vertex_groups] == ["Root", "Tip", "Unused"]

# Object provenance can survive a replaced Mesh data-block. Report the exact
# unbound object and recover only its verified source metadata, with no name
# matching and no copying another object's geometry/control identities.
for original in (obj, top, accessory):
    original["eiem_prefab_path"] = "assets/test/model.prefab"
broken = top.copy()
broken.data = top.data.copy()
assert broken.data["eiem_section"] == top.data["eiem_section"]
assert broken.data["eiem_source"] == top.data["eiem_source"]
broken.name = "Renamed_without_source_name"
bpy.context.scene.collection.objects.link(broken)
for property_name in list(broken.data.keys()):
    del broken.data[property_name]
geometry = [tuple(vertex.co) for vertex in broken.data.vertices]
collections_before = set(bpy.data.collections)
try:
    addon.create_switch_group("Must_not_create", "F24", [top, broken])
    raise AssertionError("unbound selected Mesh was accepted")
except ValueError as error:
    assert broken.name in str(error) and "来源绑定" in str(error)
assert set(bpy.data.collections) == collections_before
assert addon.restore_mesh_source_binding(broken) == "MeshSource"
assert [tuple(vertex.co) for vertex in broken.data.vertices] == geometry
assert broken.data.get("eiem_control_id") is None
assert broken.data["eiem_source"] == top.data["eiem_source"]
assert broken.data["eiem_coordinate_space"] == top.data["eiem_coordinate_space"]
restored_group = addon.create_switch_group("Restored source", "F24", [broken])
addon.delete_switch_group(restored_group)
for property_name in list(broken.data.keys()):
    del broken.data[property_name]
broken["eiem_render_section"] = "UnrelatedRenderer"
try:
    addon.restore_mesh_source_binding(broken)
    raise AssertionError("missing exact source was guessed from Mesh name")
except ValueError:
    pass
assert not broken.data.keys()
broken["eiem_render_section"] = top["eiem_render_section"]
conflict = top.copy()
conflict.data = top.data.copy()
bpy.context.scene.collection.objects.link(conflict)
conflict.data["eiem_source"] = "assets/test/another.asset"
try:
    addon.restore_mesh_source_binding(broken)
    raise AssertionError("conflicting source candidates were accepted")
except ValueError:
    pass
assert not broken.data.keys()
for temporary in (broken, conflict):
    temporary_mesh = temporary.data
    bpy.data.objects.remove(temporary, do_unlink=True)
    bpy.data.meshes.remove(temporary_mesh)

accessory.shape_key_add(name="Basis")
shape = accessory.shape_key_add(name="StockingBlend")
shape.data[0].co.z += .1
shape.value = .2
shape_control = addon.add_shape_control(accessory, shape.name, automatic=True)
shape_control.hotkey_speed = .5
assert addon.set_shape_control_hotkey(
    accessory, shape_control, "F8", "INCREASE") == "F8"
assert addon.set_shape_control_hotkey(
    accessory, shape_control, "F9", "DECREASE") == "F9"

# Shape key panel exposes independent directional hotkey controls and speed.
shape_ops, shape_props = [], []
class _ShapeLayout:
    def __init__(self):
        self.operator_context = 'EXEC_DEFAULT'
        self.use_property_split = False
        self.use_property_decorate = False
        self.enabled = True
    def box(self): return _ShapeLayout()
    def row(self, align=False): return _ShapeLayout()
    def column(self, align=False): return _ShapeLayout()
    def split(self, factor=0.5, align=False): return _ShapeLayout()
    def separator(self): pass
    def label(self, **kwargs): pass
    def prop(self, owner, name, **kwargs):
        shape_props.append((owner, name))
    def prop_search(self, owner, name, *args, **kwargs):
        shape_props.append((owner, name))
    def operator(self, identifier, **kwargs):
        op = SimpleNamespace()
        shape_ops.append((identifier, self.operator_context, kwargs, op))
        return op

shape_ctx = SimpleNamespace(object=accessory, scene=bpy.context.scene)
addon.EFF_PT_shape_controls.draw(SimpleNamespace(layout=_ShapeLayout()), shape_ctx)
record_ops = [entry for entry in shape_ops if entry[0] == "eiem.shape_key_record"]
assert len(record_ops) == 6  # record + manual + clear for INCREASE and DECREASE
assert all(entry[1] == "INVOKE_DEFAULT" for entry in record_ops)
assert any(name == "hotkey_speed" for _, name in shape_props)

# Shape key recorder supports modal wheel/combo capture, manual input, and clear.
shape_modals, shape_dialogs = [], []
shape_rec = SimpleNamespace(
    control_index=0, direction="INCREASE", clear=False, manual=False, key="",
    _status=lambda ctx, text=None: None,
    _control=lambda ctx: addon.EFF_OT_shape_key_record._control(shape_rec, ctx),
    report=lambda level, msg: None,
)
shape_rec_ctx = SimpleNamespace(
    object=accessory, scene=bpy.context.scene,
    window_manager=SimpleNamespace(
        modal_handler_add=lambda op: shape_modals.append(op),
        invoke_props_dialog=lambda op: (shape_dialogs.append(op), {'RUNNING_MODAL'})[1],
    ),
)
assert addon.EFF_OT_shape_key_record.invoke(shape_rec, shape_rec_ctx, None) == {'RUNNING_MODAL'}
assert shape_modals == [shape_rec]
assert addon.EFF_OT_shape_key_record.modal(
    shape_rec, shape_rec_ctx, SimpleNamespace(type="WHEELUPMOUSE", value="PRESS", ctrl=False, shift=False, alt=False)) == {'FINISHED'}
assert shape_control.hotkey_increase == "WHEELUP"
shape_rec.manual = True
assert addon.EFF_OT_shape_key_record.invoke(shape_rec, shape_rec_ctx, None) == {'RUNNING_MODAL'}
assert shape_rec.key == "WHEELUP" and shape_dialogs == [shape_rec]
shape_rec.key = "PAD_LB"
assert addon.EFF_OT_shape_key_record.execute(shape_rec, shape_rec_ctx) == {'FINISHED'}
assert shape_control.hotkey_increase == "PAD_LB"
shape_rec.manual = False
shape_rec.clear = True
assert addon.EFF_OT_shape_key_record.execute(shape_rec, shape_rec_ctx) == {'FINISHED'}
assert shape_control.hotkey_increase == ""
assert addon.set_shape_control_hotkey(
    accessory, shape_control, "F8", "INCREASE") == "F8"
top_group = addon.create_switch_group("TopSwitch", "F6", [top])
acc_group = addon.create_switch_group("AccessorySwitch", "F7", [accessory])
# Group membership is explicit and independent: the same Mesh can be added to
# two groups, then removed from one without changing the other.
assert obj not in addon.switch_members(top_group)
addon.add_switch_members(top_group, [obj], state=addon.switch_states(top_group)[0])
assert obj in addon.switch_members(top_group)
assert obj in addon.switch_meshes(addon.switch_states(top_group)[0])
addon.add_switch_members(acc_group, [obj])
assert obj in addon.switch_members(acc_group)
addon.remove_switch_members(top_group, [obj])
assert obj not in addon.switch_members(top_group)
assert obj in addon.switch_members(acc_group)
addon.remove_switch_members(acc_group, [obj])
assert obj not in addon.switch_members(acc_group)
shape.value = .8
accessory.hide_set(True)
addon.capture_switch_state(acc_group, addon.switch_states(acc_group)[1])
accessory.hide_set(False)

# Blender keyboard events are recorded into the finite runtime key vocabulary;
# duplicate assignments are allowed; the user owns key routing.
class KeyEvent:
    value = "PRESS"
    ctrl = shift = alt = False
    def __init__(self, event_type, **modifiers):
        self.type = event_type
        for key, value in modifiers.items(): setattr(self, key, value)

assert addon.switch_key_from_event(KeyEvent("A", ctrl=True, shift=True)) == "CTRL+SHIFT+A"
assert addon.switch_key_from_event(KeyEvent("ONE", alt=True)) == "ALT+1"
assert addon.switch_key_from_event(KeyEvent("PAGE_DOWN")) == "PAGEDOWN"
assert addon.switch_key_from_event(KeyEvent("NUMPAD_0")) == "NUMPAD0"
assert addon.switch_key_from_event(KeyEvent("NUMPAD_7", ctrl=True, alt=True)) == "CTRL+ALT+NUMPAD7"
assert addon.switch_key_from_event(KeyEvent("NUMPAD_PLUS", shift=True)) == "SHIFT+NUMPADPLUS"
assert addon.switch_key_from_event(KeyEvent("NUMPAD_MINUS")) == "NUMPADMINUS"
assert addon.switch_key_from_event(KeyEvent("NUMPAD_ASTERIX")) == "NUMPADMULTIPLY"
assert addon.switch_key_from_event(KeyEvent("NUMPAD_SLASH")) == "NUMPADDIVIDE"
assert addon.switch_key_from_event(KeyEvent("SLASH")) == "/"
assert addon.switch_key_from_event(KeyEvent("NUMPAD_PERIOD")) == "NUMPADDECIMAL"
assert addon.switch_key_from_event(KeyEvent("NUMPAD_ENTER")) == "NUMPADENTER"
assert addon.switch_key_from_event(KeyEvent("SEMI_COLON")) == "SEMICOLON"
assert addon.switch_key_from_event(KeyEvent("BUTTON4MOUSE", ctrl=True)) == "CTRL+MOUSE4"
assert addon.classify_switch_key_event(KeyEvent("WHEELUPMOUSE")) == ("KEY", "WHEELUP")
assert addon.validate_switch_key("ctrl+pad_cross") == "CTRL+PAD_A"
assert addon.validate_switch_key("joy_axis2_neg") == "JOY_AXIS2_NEG"
assert addon.classify_switch_key_event(KeyEvent("A")) == ("KEY", "A")
assert addon.classify_switch_key_event(KeyEvent("LEFT_CTRL")) == ("WAIT", None)
assert addon.classify_switch_key_event(KeyEvent("ESC")) == ("CANCEL", None)
assert addon.classify_switch_key_event(
    KeyEvent("F8", ctrl=True, shift=True)) == ("KEY", "CTRL+SHIFT+F8")
assert addon.classify_switch_key_event(KeyEvent("MOUSEMOVE"))[0] == "INVALID"
recorded_key = addon.switch_key_from_event(KeyEvent("G", alt=True))
recorded_group = addon.create_switch_group(
    "CreatedWithRecordedKey", recorded_key, [obj])
assert recorded_group["eiem_key"] == "ALT+G"
addon.delete_switch_group(recorded_group)

# The creation command must arm a modal recorder before creating anything,
# then forward the captured chord into the confirmation that creates the group.
modal_handlers = []
dialog_ops = []
confirm_calls = []
statuses = []
reports = []
fake_props = SimpleNamespace(is_property_set=lambda name: False)
recorder = SimpleNamespace(
    properties=fake_props,
    group_name="RecordedGroup",
    key="F6",
    include_meshes=True,
    object_names="",
    confirm=False,
    manual=False,
    selected_meshes=addon.EFF_OT_switch_create.selected_meshes,
    _status=lambda ctx, text=None: statuses.append(text),
    report=lambda level, msg: reports.append((level, msg)),
)
fake_wm = SimpleNamespace(
    modal_handler_add=lambda op: modal_handlers.append(op),
    invoke_props_dialog=lambda op: (dialog_ops.append(op), {'RUNNING_MODAL'})[1],
)
fake_ctx = SimpleNamespace(window_manager=fake_wm, selected_objects=[obj])
assert addon.EFF_OT_switch_create.invoke(recorder, fake_ctx, None) == {'RUNNING_MODAL'}
assert modal_handlers == [recorder]
assert json.loads(recorder.object_names) == [obj.name]
assert addon.EFF_OT_switch_create.modal(recorder, fake_ctx, KeyEvent("LEFT_CTRL")) == {'RUNNING_MODAL'}
assert addon.EFF_OT_switch_create.modal(recorder, fake_ctx, KeyEvent("MOUSEMOVE")) == {'RUNNING_MODAL'}
saved_bpy = addon.bpy
try:
    class _FakeSwitchCreate:
        def __call__(self, mode, **kwargs):
            confirm_calls.append((mode, kwargs))
            return {'RUNNING_MODAL'}
    fake_ops = SimpleNamespace(eiem=SimpleNamespace(switch_create=_FakeSwitchCreate()))
    addon.bpy = SimpleNamespace(ops=fake_ops)
    assert addon.EFF_OT_switch_create.modal(
        recorder, fake_ctx, KeyEvent("G", ctrl=True)) == {'CANCELLED'}
    assert confirm_calls == [('INVOKE_DEFAULT', {
        'confirm': True,
        'group_name': 'RecordedGroup',
        'key': 'CTRL+G',
        'include_meshes': True,
        'object_names': json.dumps([obj.name], ensure_ascii=False),
    })]
    assert addon.EFF_OT_switch_create.modal(
        recorder, fake_ctx, KeyEvent("ESC")) == {'CANCELLED'}
finally:
    addon.bpy = saved_bpy

# Confirm invocation opens the dialog and displays the recorded key with a re-record button.
recorder.confirm = True
recorder.properties = SimpleNamespace(is_property_set=lambda name: name == "object_names")
assert addon.EFF_OT_switch_create.invoke(recorder, fake_ctx, None) == {'RUNNING_MODAL'}
assert dialog_ops == [recorder]

drawn_props, drawn_labels, drawn_ops = [], [], []
class _DialogLayout:
    operator_context = 'EXEC_DEFAULT'
    def row(self, align=False):
        return self
    def prop(self, owner, name, **kwargs):
        drawn_props.append(name)
    def label(self, text='', **kwargs):
        drawn_labels.append(text)
    def operator(self, identifier, **kwargs):
        op = SimpleNamespace()
        drawn_ops.append((identifier, self.operator_context, op))
        return op
confirm_view = SimpleNamespace(
    layout=_DialogLayout(),
    group_name="RecordedGroup",
    key="CTRL+G",
    include_meshes=True,
    object_names=json.dumps([obj.name]),
    manual=False,
)
addon.EFF_OT_switch_create.draw(confirm_view, bpy.context)
assert "key" not in drawn_props and "group_name" in drawn_props
assert any("CTRL+G" in text for text in drawn_labels)
assert drawn_ops and drawn_ops[0][0] == "eiem.switch_create" and drawn_ops[0][1] == "INVOKE_DEFAULT"
assert drawn_ops[0][2].confirm is False
assert drawn_ops[0][2].group_name == "RecordedGroup" and drawn_ops[0][2].object_names == json.dumps([obj.name])

assert bpy.ops.eiem.switch_create(
    "EXEC_DEFAULT", group_name="ConfirmedWithEnteredKey", key="CTRL+G",
    object_names=json.dumps([obj.name])) == {'FINISHED'}
confirmed_group = bpy.context.scene.eiem_switch_active
assert confirmed_group.name == "ConfirmedWithEnteredKey"
assert confirmed_group["eiem_key"] == "CTRL+G"
addon.delete_switch_group(confirmed_group)
assert addon.set_switch_group_key(top_group, "Ctrl+Shift+F8") == "CTRL+SHIFT+F8"
assert addon.set_switch_group_key(acc_group, "shift+ctrl+f8") == "CTRL+SHIFT+F8"
assert acc_group["eiem_key"] == top_group["eiem_key"]
addon.set_switch_group_key(acc_group, "F7")
assert addon.set_switch_group_key(
    top_group, "Ctrl+Alt+Numpad7") == "CTRL+ALT+NUMPAD7"
assert top_group["eiem_key"] == "CTRL+ALT+NUMPAD7"
variant = top.copy()
variant.data = top.data.copy()
variant.name = "Variant"
bpy.context.scene.collection.objects.link(variant)
variant_material = material.copy()
variant_material["eiem_source"] = "assets/test/other.mat"
variant.data.materials[0] = variant_material
variant_state = addon.add_switch_state(top_group, "Other style")
addon.assign_switch_meshes(variant_state, [variant])
variant_state.objects.link(top)  # one Mesh may be visible in several snapshots
assert variant not in addon.switch_meshes(addon.switch_states(top_group)[0])
assert top in addon.switch_meshes(addon.switch_states(top_group)[0])
assert top in addon.switch_meshes(variant_state)

# Drag/reorder semantics change the cycle sequence while stable state values
# and snapshot membership remain attached to their original collections.
state_values = {state.name: value for state, value in zip(
    addon.switch_states(top_group), addon.switch_state_values(top_group))}
assert addon.reorder_switch_state(top_group, variant_state, 1) == 1
assert [state.name for state in addon.switch_states(top_group)] == [
    "款式 1", "Other style", "款式 2"]
assert {state.name: value for state, value in zip(
    addon.switch_states(top_group), addon.switch_state_values(top_group))} == state_values

# Operator-driven UP/DOWN buttons and GRIP drag reorder both update order and active index.
bpy.context.scene.eiem_switch_active = top_group
top_group.eiem_switch_state_index = 1
assert bpy.ops.eiem.switch_state(action="MOVE_UP", state_name="Other style") == {'FINISHED'}
assert [state.name for state in addon.switch_states(top_group)] == [
    "Other style", "款式 1", "款式 2"]
assert top_group.eiem_switch_state_index == 0
assert bpy.ops.eiem.switch_state(action="MOVE_DOWN", state_name="") == {'FINISHED'}
assert [state.name for state in addon.switch_states(top_group)] == [
    "款式 1", "Other style", "款式 2"]
assert top_group.eiem_switch_state_index == 1

class _DragEvent:
    def __init__(self, event_type, value="PRESS", mouse_y=200):
        self.type = event_type
        self.value = value
        self.mouse_y = mouse_y

cursor_calls = []
drag_modals = []
drag_redraws = []
drag_statuses = []
drag_ctx = SimpleNamespace(
    scene=bpy.context.scene,
    preferences=SimpleNamespace(system=SimpleNamespace(ui_scale=1.5, pixel_size=1.0)),
    window=SimpleNamespace(
        cursor_modal_set=lambda mode: cursor_calls.append(("set", mode)),
        cursor_modal_restore=lambda: cursor_calls.append(("restore", None)),
    ),
    window_manager=SimpleNamespace(modal_handler_add=lambda op: drag_modals.append(op)),
    workspace=SimpleNamespace(status_text_set=lambda text=None: drag_statuses.append(text)),
    area=SimpleNamespace(tag_redraw=lambda: drag_redraws.append(True)),
)
drag_op = SimpleNamespace(
    state_name="款式 2",
    _status=lambda ctx, text=None: addon.EFF_OT_switch_state_drag._status(None, ctx, text),
    _cleanup=lambda ctx: addon.EFF_OT_switch_state_drag._cleanup(drag_op, ctx),
    report=lambda level, msg: None,
)
# Invoked from a Blender button click (LEFTMOUSE RELEASE): enters grab-move mode,
# reorders on mouse move / wheel / arrow keys, confirms on LEFTMOUSE PRESS.
assert addon.EFF_OT_switch_state_drag.invoke(
    drag_op, drag_ctx, _DragEvent("LEFTMOUSE", "RELEASE", mouse_y=200)) == {'RUNNING_MODAL'}
assert drag_op._drop_on_release is False
assert top_group.eiem_switch_state_index == 2
assert addon._dragging_state_pointer == addon.switch_states(top_group)[2].as_pointer()
assert cursor_calls[-1] == ("set", "MOVE_Y")
assert addon.EFF_OT_switch_state_drag.modal(
    drag_op, drag_ctx, _DragEvent("INBETWEEN_MOUSEMOVE", "NOTHING", mouse_y=235)) == {'RUNNING_MODAL'}
assert [state.name for state in addon.switch_states(top_group)] == [
    "款式 1", "款式 2", "Other style"]
assert top_group.eiem_switch_state_index == 1
assert addon.EFF_OT_switch_state_drag.modal(
    drag_op, drag_ctx, _DragEvent("WHEELUPMOUSE", "PRESS", mouse_y=235)) == {'RUNNING_MODAL'}
assert [state.name for state in addon.switch_states(top_group)] == [
    "款式 2", "款式 1", "Other style"]
assert top_group.eiem_switch_state_index == 0
assert addon.EFF_OT_switch_state_drag.modal(
    drag_op, drag_ctx, _DragEvent("DOWN_ARROW", "PRESS", mouse_y=235)) == {'RUNNING_MODAL'}
assert [state.name for state in addon.switch_states(top_group)] == [
    "款式 1", "款式 2", "Other style"]
assert addon.EFF_OT_switch_state_drag.modal(
    drag_op, drag_ctx, _DragEvent("LEFTMOUSE", "PRESS", mouse_y=235)) == {'FINISHED'}
assert addon._dragging_state_pointer == 0
assert cursor_calls[-1] == ("restore", None)

# Cancelling with ESC restores original order and active index.
assert addon.EFF_OT_switch_state_drag.invoke(
    drag_op, drag_ctx, _DragEvent("LEFTMOUSE", "PRESS", mouse_y=200)) == {'RUNNING_MODAL'}
assert drag_op._drop_on_release is True
assert addon.EFF_OT_switch_state_drag.modal(
    drag_op, drag_ctx, _DragEvent("MOUSEMOVE", "NOTHING", mouse_y=160)) == {'RUNNING_MODAL'}
assert [state.name for state in addon.switch_states(top_group)] == [
    "款式 1", "Other style", "款式 2"]
assert addon.EFF_OT_switch_state_drag.modal(
    drag_op, drag_ctx, _DragEvent("ESC", "PRESS", mouse_y=160)) == {'CANCELLED'}
assert [state.name for state in addon.switch_states(top_group)] == [
    "款式 1", "款式 2", "Other style"]
assert top_group.eiem_switch_state_index == 1
assert addon._dragging_state_pointer == 0

# Press-drag-release mode drops on LEFTMOUSE RELEASE.
assert addon.EFF_OT_switch_state_drag.invoke(
    drag_op, drag_ctx, _DragEvent("LEFTMOUSE", "PRESS", mouse_y=200)) == {'RUNNING_MODAL'}
assert addon.EFF_OT_switch_state_drag.modal(
    drag_op, drag_ctx, _DragEvent("MOUSEMOVE", "NOTHING", mouse_y=160)) == {'RUNNING_MODAL'}
assert addon.EFF_OT_switch_state_drag.modal(
    drag_op, drag_ctx, _DragEvent("LEFTMOUSE", "RELEASE", mouse_y=160)) == {'FINISHED'}
assert [state.name for state in addon.switch_states(top_group)] == [
    "款式 1", "Other style", "款式 2"]
assert {state.name: value for state, value in zip(
    addon.switch_states(top_group), addon.switch_state_values(top_group))} == state_values

# UIList row draws the GRIP handle with INVOKE_DEFAULT and highlights active drag item.
row_ops = []
class _ListRow:
    def __init__(self):
        self.operator_context = 'EXEC_DEFAULT'
    def row(self, align=False):
        return _ListRow()
    def operator(self, identifier, **kwargs):
        op = SimpleNamespace()
        row_ops.append((identifier, self.operator_context, kwargs, op))
        return op
    def prop(self, *args, **kwargs):
        pass
    def label(self, *args, **kwargs):
        pass

addon._dragging_state_pointer = variant_state.as_pointer()
try:
    addon.EFF_UL_switch_states.draw_item(
        None, bpy.context, _ListRow(), top_group, variant_state, 0,
        top_group, "eiem_switch_state_index", 1)
finally:
    addon._dragging_state_pointer = 0
drag_draw = next(entry for entry in row_ops if entry[0] == "eiem.switch_state_drag")
assert drag_draw[1] == "INVOKE_DEFAULT"
assert drag_draw[2].get("emboss") is True and drag_draw[2].get("depress") is True
assert drag_draw[3].state_name == variant_state.name

# Default and preview are distinct. Restoring recovers pre-existing eye state.
accessory.hide_set(True)
addon.preview_switch(top_group, next(
    state for state in addon.switch_states(top_group) if state.name == "款式 2"))
addon.preview_switch(acc_group, addon.switch_states(acc_group)[0])
assert top.hide_get() and variant.hide_get() and not accessory.hide_get()
assert abs(shape.value - .8) < 1e-6
assert addon.switch_states(top_group)[0]["eiem_default"]
addon.restore_switch_preview()
assert not top.hide_get() and not variant.hide_get() and accessory.hide_get()
assert abs(shape.value - .8) < 1e-6

plan = addon.plan_switch_export([top])
assert plan["objects"] == [top] and len(plan["groups"]) == 1
plan = addon.plan_switch_export([obj, top, accessory, variant])
assert set(plan["objects"]) == {obj, top, accessory, variant}
assert len(plan["sources"]) == 1 and len(plan["groups"]) == 2
declarations, bindings, hotkeys = addon.plan_shape_controls(plan["objects"])
assert len(hotkeys) == 2
assert {entry["key"] for entry in hotkeys} == {"F8", "F9"}
assert next(entry for entry in hotkeys if entry["key"] == "F8")["target"] == 1
assert next(entry for entry in hotkeys if entry["key"] == "F9")["target"] == 0
assert len(bpy.data.armatures) == 1
saved = output / "author.blend"
bpy.ops.wm.save_as_mainfile(filepath=str(saved))
bpy.ops.wm.open_mainfile(filepath=str(saved))
top = bpy.data.objects["Top"]
obj = bpy.data.objects["Always"]
accessory = bpy.data.objects["Accessory"]
variant = bpy.data.objects["Variant"]
top_group = bpy.data.collections["TopSwitch"]
acc_group = bpy.data.collections["AccessorySwitch"]
assert len(addon.switch_groups()) == 2
assert top_group["eiem_key"] == "CTRL+ALT+NUMPAD7"
selected = [obj, top, accessory, variant]
plan = addon.plan_switch_export(selected)
# Current authoring semantics are independent of native source preparation.
# This synthetic scene intentionally has no manifest and must not be published.
assert bpy.ops.eiem.export_package.get_rna_type().properties["include_switches"].default is True
static_plan = addon.plan_switch_export(selected, include_switches=False)
assert not static_plan["groups"]
assert len(addon.plan_switch_export(selected)["groups"]) == 2
empty_state = next(state for state in addon.switch_states(top_group)
                   if state.name == "款式 2")
addon.set_switch_default(top_group, empty_state)
addon.preview_switch(top_group, empty_state)
static_plan = addon.plan_switch_export(selected, include_switches=False)
assert top in static_plan["hidden"] and variant in static_plan["hidden"]
addon.restore_switch_preview()
addon.set_switch_default(top_group, addon.switch_states(top_group)[0])

# Same-key groups are valid, and overlapping membership retains both bindings.
acc_group["eiem_key"] = "CTRL+ALT+NUMPAD7"
assert len(addon.plan_switch_export(selected)["groups"]) == 2
acc_group["eiem_key"] = "F7"
addon.switch_states(acc_group)[0].objects.link(top)
assert len(addon.plan_switch_export(selected)["bindings"][top]) == 2
addon.switch_states(acc_group)[0].objects.unlink(top)

# UI operator properties may retain the name of a state deleted by the prior
# click. The list-side minus must always resolve its current active index.
bpy.context.scene.eiem_switch_active = top_group
top_group.eiem_switch_state_index = 1
assert bpy.ops.eiem.switch_state(
    action="REMOVE_ACTIVE", state_name="Already Deleted") == {'FINISHED'}
assert bpy.data.collections.get("Other style") is None
assert [state.name for state in addon.switch_states(top_group)] == [
    "款式 1", "款式 2"]
assert bpy.data.objects.get("Variant") == variant

# Blender invokes Panel.draw with a restricted context that forbids writes to
# ID data-blocks. Drawing must clamp a stale list index locally, never assign it.
class RestrictedGroup:
    def __init__(self):
        object.__setattr__(self, "name", "Restricted")
        object.__setattr__(self, "eiem_switch_state_index", 99)
    def __setattr__(self, name, value):
        if name == "eiem_switch_state_index":
            raise AttributeError("Writing to ID classes in this context is not allowed")
        object.__setattr__(self, name, value)
    def get(self, name, default=None):
        return {"eiem_switch_group": True, "eiem_key": "F12"}.get(name, default)

class PanelLayout:
    def panel(self, *args, **kwargs):
        return self, None

    def __getattr__(self, name):
        def call(*args, **kwargs):
            return self
        return call

restricted_group = RestrictedGroup()
restricted_states = [SimpleNamespace(name="A"), SimpleNamespace(name="B")]
saved_functions = addon.switch_groups, addon.switch_members, addon.switch_states
try:
    addon.switch_groups = lambda scene: [restricted_group]
    addon.switch_members = lambda group: []
    addon.switch_states = lambda group: restricted_states
    restricted_context = SimpleNamespace(
        scene=SimpleNamespace(eiem_switch_active=restricted_group),
        object=None)
    addon.EFF_PT_switches.draw(
        SimpleNamespace(layout=PanelLayout()), restricted_context)
finally:
    addon.switch_groups, addon.switch_members, addon.switch_states = saved_functions

# Deleting an authoring group removes its snapshots but never its Meshes.
addon.delete_switch_group(acc_group)
assert bpy.data.objects.get("Accessory") == accessory
assert bpy.data.collections.get("AccessorySwitch") is None
assert len(addon.switch_groups()) == 1
assert bpy.context.scene.eiem_switch_active is None

# Re-registering the add-on does not erase project semantics.
addon.unregister()
addon.register()
assert len(addon.plan_switch_export(selected)["groups"]) == 1

addon.unregister()
print("EFF_SWITCHES_OK authoring, persistence, preview and planning")
