"""Author and compile Blender Shape Key and outfit-switch controls.

The public functions in this module operate on Blender data-blocks.  Panels,
operators, package I/O and add-on registration remain in the main add-on so
the authoring model can be tested without duplicating UI behavior.
"""

import json
import math
import re
import uuid

import bpy


def parse_json_property(owner, name, default):
    try:
        return json.loads(owner.get(name, json.dumps(default)))
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


def author_identity(owner, peers):
    """Stable .blend identity; data copies become independent without user IDs."""
    identity = str(owner.get("eiem_control_id", ""))
    if not re.fullmatch(r"[0-9a-f]{16}", identity):
        identity = uuid.uuid4().hex[:16]
        owner["eiem_control_id"] = identity
        owner["eiem_control_owner"] = owner.name
    duplicates = [peer for peer in peers if peer.get("eiem_control_id") == identity]
    if len(duplicates) > 1:
        original = next(
            (peer for peer in duplicates
             if peer.name == peer.get("eiem_control_owner")),
            sorted(duplicates, key=lambda peer: peer.name)[0],
        )
        for peer in duplicates:
            if peer != original:
                peer["eiem_control_id"] = uuid.uuid4().hex[:16]
            peer["eiem_control_owner"] = peer.name
    owner["eiem_control_owner"] = owner.name
    return owner["eiem_control_id"]


def add_shape_control(obj, name, automatic=False):
    keys = obj.data.shape_keys
    key = keys.key_blocks.get(name) if keys else None
    if key is None or key == keys.reference_key:
        raise ValueError("请先选择一个非 Basis 的形态键")
    for control in obj.data.eiem_shape_controls:
        if control.shape == name:
            control.enabled = True
            control.automatic = automatic
            return control
    control = obj.data.eiem_shape_controls.add()
    control.shape = name
    control.automatic = automatic
    control.identity = uuid.uuid4().hex[:16]
    control.label = name
    control.default = key.value
    control.minimum = key.slider_min
    control.maximum = key.slider_max
    return control


def sync_new_shape_controls(obj):
    """Controls follow existing keys, including deletion of the Key datablock."""
    keys = obj.data.shape_keys
    # Blender keeps Mesh custom properties when keys are removed or a Mesh is
    # copied. Neither automatic nor explicit controls can outlive their key.
    names = set(keys.key_blocks.keys()) if keys else set()
    for index in reversed(range(len(obj.data.eiem_shape_controls))):
        if obj.data.eiem_shape_controls[index].shape not in names:
            obj.data.eiem_shape_controls.remove(index)
    if not keys:
        return
    native = {
        frame["key"]
        for channel in parse_json_property(
            obj.data, "eiem_blend_shapes_json", [])
        for frame in channel.get("frames", [])
    }
    declared = {control.shape for control in obj.data.eiem_shape_controls}
    for key in keys.key_blocks:
        if (key != keys.reference_key and key.name not in native
                and key.name not in declared):
            add_shape_control(obj, key.name, automatic=True)


_SHAPE_META_CACHE = {}


def _blend_shape_channel_lookup(mesh):
    raw = mesh.get("eiem_blend_shapes_json", "")
    if not raw:
        return {}
    use_cache = isinstance(raw, str)
    if use_cache:
        cached = _SHAPE_META_CACHE.get(raw)
        if cached is not None:
            return cached
    lookup = {}
    for channel in parse_json_property(mesh, "eiem_blend_shapes_json", []):
        frames = channel.get("frames", [])
        cname = channel["name"]
        multi = len(frames) != 1
        for frame in frames:
            fkey = frame.get("key")
            if fkey is not None:
                lookup[fkey] = (cname, multi)
    if use_cache:
        if len(_SHAPE_META_CACHE) > 64:
            _SHAPE_META_CACHE.clear()
        _SHAPE_META_CACHE[raw] = lookup
    return lookup


def shape_channel_name(obj, key):
    channel_name = key.name
    entry = _blend_shape_channel_lookup(obj.data).get(key.name)
    if entry is not None:
        if entry[1]:
            raise ValueError(
                "多帧形态键暂不支持切换控制：" + key.name)
        channel_name = entry[0]
    if (not channel_name.strip() or channel_name != channel_name.strip()
            or any(char in channel_name for char in "=\r\n")
            or len(channel_name.encode("utf-8")) >= 192):
        raise ValueError(
            "形态键名称不能包含换行/等号/首尾空格，UTF-8 长度须小于 192："
            + channel_name)
    return channel_name


def switch_groups(scene=None):
    scene = scene or bpy.context.scene
    return sorted(
        (collection for collection in scene.collection.children_recursive
         if collection.get("eiem_switch_group")),
        key=lambda collection: collection.name,
    )


def switch_states(group):
    return [collection for collection in group.children
            if collection.get("eiem_switch_state")]


def switch_state_values(group):
    states = switch_states(group)
    counter = max(
        int(group.get("eiem_next_state", 0)),
        max((int(state.get("eiem_state_value", -1)) + 1
             for state in states), default=0),
    )
    used = set()
    for state in states:
        value = int(state.get("eiem_state_value", -1))
        if value < 0 or value in used:
            value = counter
            counter += 1
            state["eiem_state_value"] = value
        used.add(value)
    group["eiem_next_state"] = counter
    return [int(state["eiem_state_value"]) for state in states]


def switch_meshes(state):
    return [obj for obj in state.all_objects if obj.type == "MESH"]


def switch_members(group):
    """All Meshes controlled by a group; child links remain snapshot data."""
    result = []
    seen = set()
    candidates = list(group.objects) + [
        obj for state in switch_states(group) for obj in switch_meshes(state)
    ]
    for obj in candidates:
        if obj.type == "MESH" and obj.as_pointer() not in seen:
            seen.add(obj.as_pointer())
            result.append(obj)
    return result


def capture_switch_state(group, state, context=None):
    """Record the current viewport visibility as one outfit look."""
    context = context or bpy.context
    members = switch_members(group)
    if not members:
        raise ValueError("当前切换组没有网格")
    # Old author files stored membership only as the union of state children.
    # Recording a snapshot upgrades that relation to an explicit member pool.
    for obj in members:
        if obj.name not in group.objects:
            group.objects.link(obj)
    for obj in members:
        visible = (obj.name in context.view_layer.objects
                   and not obj.hide_get(view_layer=context.view_layer))
        if visible and obj.name not in state.objects:
            state.objects.link(obj)
        elif not visible and obj.name in state.objects:
            state.objects.unlink(obj)
    return state


def validate_switch_key(value):
    if __package__:
        from . import eiem_native_export
    else:
        import eiem_native_export
    try:
        return eiem_native_export.input_keys().canonical_key(value)
    except ValueError as error:
        raise ValueError("快捷键无效：" + str(value)) from error


def switch_key_from_event(event):
    """Translate one Blender key, mouse click, or wheel step."""
    event_type = str(getattr(event, "type", "")).upper()
    value = getattr(event, "value", "")
    if value != "PRESS" and not (event_type.startswith("WHEEL") and value == "NOTHING"):
        raise ValueError("请按下一个键")
    aliases = {
        "ZERO": "0", "ONE": "1", "TWO": "2", "THREE": "3",
        "FOUR": "4", "FIVE": "5", "SIX": "6", "SEVEN": "7",
        "EIGHT": "8", "NINE": "9", "DEL": "DELETE", "RET": "ENTER",
        "NUMPAD_ENTER": "NUMPADENTER", "LEFT_ARROW": "LEFT",
        "NUMPAD_0": "NUMPAD0", "NUMPAD_1": "NUMPAD1",
        "NUMPAD_2": "NUMPAD2", "NUMPAD_3": "NUMPAD3",
        "NUMPAD_4": "NUMPAD4", "NUMPAD_5": "NUMPAD5",
        "NUMPAD_6": "NUMPAD6", "NUMPAD_7": "NUMPAD7",
        "NUMPAD_8": "NUMPAD8", "NUMPAD_9": "NUMPAD9",
        "NUMPAD_PLUS": "NUMPADPLUS", "NUMPAD_MINUS": "NUMPADMINUS",
        "NUMPAD_ASTERIX": "NUMPADMULTIPLY",
        "NUMPAD_SLASH": "NUMPADDIVIDE",
        "NUMPAD_PERIOD": "NUMPADDECIMAL",
        "RIGHT_ARROW": "RIGHT", "UP_ARROW": "UP", "DOWN_ARROW": "DOWN",
        "PAGE_UP": "PAGEUP", "PAGE_DOWN": "PAGEDOWN",
        "BACK_SPACE": "BACKSPACE", "CAPS_LOCK": "CAPSLOCK",
        "ACCENT_GRAVE": "TILDE", "GRLESS": "OEM102",
        "SLASH": "/", "SEMI_COLON": "SEMICOLON",
        "LEFT_BRACKET": "LEFTBRACKET", "RIGHT_BRACKET": "RIGHTBRACKET",
        "LEFT_CTRL": "LEFTCTRL", "RIGHT_CTRL": "RIGHTCTRL",
        "LEFT_SHIFT": "LEFTSHIFT", "RIGHT_SHIFT": "RIGHTSHIFT",
        "LEFT_ALT": "LEFTALT", "RIGHT_ALT": "RIGHTALT",
        "APP": "APPS", "MEDIA_PLAY": "MEDIAPLAYPAUSE", "MEDIA_STOP": "MEDIASTOP",
        "MEDIA_FIRST": "MEDIAPREVIOUS", "MEDIA_LAST": "MEDIANEXT",
        "LEFTMOUSE": "MOUSE1", "RIGHTMOUSE": "MOUSE2", "MIDDLEMOUSE": "MOUSE3",
        "BUTTON4MOUSE": "MOUSE4", "BUTTON5MOUSE": "MOUSE5",
        "WHEELUPMOUSE": "WHEELUP", "WHEELDOWNMOUSE": "WHEELDOWN",
        "WHEELLEFTMOUSE": "WHEELLEFT", "WHEELRIGHTMOUSE": "WHEELRIGHT",
    }
    key = aliases.get(event_type, event_type)
    modifiers = []
    if bool(getattr(event, "ctrl", False)):
        modifiers.append("CTRL")
    if bool(getattr(event, "shift", False)):
        modifiers.append("SHIFT")
    if bool(getattr(event, "alt", False)):
        modifiers.append("ALT")
    if bool(getattr(event, "oskey", False)):
        modifiers.append("WIN")
    return validate_switch_key("+".join(modifiers + [key]))


def classify_switch_key_event(event):
    """Classify a modal recording event without consuming unrelated input."""
    event_type = str(getattr(event, "type", "")).upper()
    value = getattr(event, "value", "")
    if value != "PRESS" and not (event_type.startswith("WHEEL") and value == "NOTHING"):
        return "WAIT", None
    modifiers = any(bool(getattr(event, name, False))
                    for name in ("ctrl", "shift", "alt", "oskey"))
    if event_type == "ESC" and not modifiers:
        return "CANCEL", None
    if event_type in {"LEFT_CTRL", "RIGHT_CTRL", "LEFT_SHIFT", "RIGHT_SHIFT",
                      "LEFT_ALT", "RIGHT_ALT", "OSKEY"}:
        return "WAIT", None
    try:
        return "KEY", switch_key_from_event(event)
    except ValueError:
        return "INVALID", None


def set_switch_group_key(group, key, scene=None):
    scene = scene or bpy.context.scene
    key = validate_switch_key(key)
    from . import eiem_shortcut_ui
    groups = switch_groups(scene)
    for item in scene.eiem_shortcut_commands:
        if item.group is None and eiem_shortcut_ui.legacy_owner(item, groups) == group:
            item.group, item.key = group, ''
    group["eiem_key"] = key
    return key


def material_switch_definition(group):
    identity = str(group.identity).lower()
    if not re.fullmatch(r"[0-9a-f]{16}", identity):
        raise ValueError("材质切换组缺少稳定 ID")
    label = str(group.label).strip()
    if not label or any(char in label for char in "\r\n"):
        raise ValueError("材质切换组名称不能为空或包含换行")
    options = [option.material for option in group.options]
    if len(options) < 2 or any(material is None or not material.get("eiem_section")
                               for material in options):
        raise ValueError("材质切换至少需要两个已导入的 EFF 材质")
    if len({int(material.as_pointer()) for material in options}) != len(options):
        raise ValueError("材质切换选项不能重复")
    default = int(group.default_option)
    if not 0 <= default < len(options):
        raise ValueError("材质切换默认项超出选项范围")
    return dict(identity=identity, label=label,
                key=validate_switch_key(group.key) if group.key else "",
                slot=int(group.slot_index), options=options, default=default)


def material_switch_export_options(definition, include_switches=True):
    options = definition['options']
    return options if include_switches else [options[definition['default']]]


def shape_controls_in_scene(scene=None):
    """Yield each shared Mesh control once, together with one scene object."""
    scene = scene or bpy.context.scene
    seen = set()
    for obj in scene.objects:
        if obj.type != "MESH" or not hasattr(obj.data, "eiem_shape_controls"):
            continue
        identity = obj.data.as_pointer()
        if identity in seen:
            continue
        seen.add(identity)
        for control in obj.data.eiem_shape_controls:
            yield obj, control


def set_shape_control_hotkey(obj, control, key, direction, scene=None):
    """Assign one explicit increase/decrease Shape Key chord."""
    scene = scene or bpy.context.scene
    if direction not in {"INCREASE", "DECREASE"}:
        raise ValueError("形态键按键方向无效")
    attribute = ("hotkey_increase" if direction == "INCREASE"
                 else "hotkey_decrease")
    key = str(key).strip()
    if not key:
        setattr(control, attribute, "")
        return ""
    key = validate_switch_key(key)
    setattr(control, attribute, key)
    return key


def add_switch_state(group, name):
    state = bpy.data.collections.new(name)
    group.children.link(state)
    state["eiem_switch_state"] = True
    state["eiem_default"] = len(switch_states(group)) == 1
    return state


def set_switch_state_order(group, ordered_states):
    """Apply one explicit cycle order without changing stable state values."""
    current = switch_states(group)
    ordered_states = list(ordered_states)
    if (len(ordered_states) != len(current)
            or {state.as_pointer() for state in ordered_states}
            != {state.as_pointer() for state in current}):
        raise ValueError("款式顺序与当前切换组不匹配")
    for state in current:
        group.children.unlink(state)
    for state in ordered_states:
        group.children.link(state)


def reorder_switch_state(group, state, target_index):
    """Move one state in the cycle and return its clamped new index."""
    states = switch_states(group)
    if state not in states:
        raise ValueError("款式不属于当前切换组")
    source_index = states.index(state)
    target_index = max(0, min(len(states) - 1, int(target_index)))
    if source_index == target_index:
        return source_index
    states.pop(source_index)
    states.insert(target_index, state)
    set_switch_state_order(group, states)
    return target_index


def set_switch_default(group, state):
    for candidate in switch_states(group):
        candidate["eiem_default"] = candidate == state


def restore_switch_preview(objects=None, context=None):
    context = context or bpy.context
    objects = list(objects) if objects is not None else list(context.scene.objects)
    for obj in objects:
        saved = parse_json_property(obj, "eiem_preview_json", {})
        previous = saved.pop(context.view_layer.name, None)
        if previous is not None:
            obj.hide_set(previous, view_layer=context.view_layer)
            if saved:
                obj["eiem_preview_json"] = json.dumps(saved)
            else:
                del obj["eiem_preview_json"]


def preview_switch(group, state, context=None):
    context = context or bpy.context
    visible = set(switch_meshes(state))
    for obj in switch_members(group):
        if obj.name not in context.view_layer.objects:
            continue
        saved = parse_json_property(obj, "eiem_preview_json", {})
        saved.setdefault(
            context.view_layer.name,
            obj.hide_get(view_layer=context.view_layer),
        )
        obj["eiem_preview_json"] = json.dumps(saved)
        obj.hide_set(obj not in visible, view_layer=context.view_layer)


def assign_switch_meshes(state, objects, scene=None):
    scene = scene or bpy.context.scene
    objects = list(objects)
    validate_switch_meshes(objects)
    restore_switch_preview(objects)
    target_group = next(
        (group for group in switch_groups(scene)
         if state in switch_states(group)), None) if state else None
    for obj in objects:
        # Membership is independent per switch group. Moving an object to a
        # different state changes only the selected target group, preserving
        # snapshots in every other group so overlap remains valid.
        if target_group is not None:
            for previous in switch_states(target_group):
                if obj.name in previous.objects:
                    previous.objects.unlink(obj)
        if target_group is not None:
            if obj.name not in target_group.objects:
                target_group.objects.link(obj)
            if obj.name not in state.objects:
                state.objects.link(obj)
        if not obj.users_collection:
            scene.collection.objects.link(obj)


def add_switch_members(group, objects, scene=None, state=None):
    """Add selected EFF Meshes to a group without touching other groups.

    Newly added members are placed in the selected state (or the first state)
    so the group has a visible, deterministic default for them. Existing
    state snapshots are left unchanged.
    """
    scene = scene or bpy.context.scene
    if not group or not group.get("eiem_switch_group"):
        raise ValueError("当前切换组不存在")
    objects = list(objects)
    validate_switch_meshes(objects)
    states = switch_states(group)
    if not states:
        raise ValueError("当前切换组没有款式")
    target = state if state in states else states[0]
    existing = set(switch_members(group))
    for obj in objects:
        if obj not in existing:
            group.objects.link(obj)
            target.objects.link(obj)
        elif obj.name not in group.objects:
            group.objects.link(obj)
    return [obj for obj in objects if obj in switch_members(group)]


def remove_switch_members(group, objects, scene=None, context=None):
    """Remove selected Meshes from one group while retaining the Meshes."""
    scene = scene or bpy.context.scene
    context = context or bpy.context
    if not group or not group.get("eiem_switch_group"):
        raise ValueError("当前切换组不存在")
    objects = list(objects)
    if any(obj.type != "MESH" for obj in objects):
        raise ValueError("只能移出 Mesh")
    restore_switch_preview(objects, context)
    for obj in objects:
        if obj.name in group.objects:
            group.objects.unlink(obj)
        for state in switch_states(group):
            if obj.name in state.objects:
                state.objects.unlink(obj)
    return objects


def validate_switch_meshes(objects):
    if not objects:
        raise ValueError("请先选择 EFF 网格部件")
    non_meshes = [obj.name for obj in objects if obj.type != "MESH"]
    if non_meshes:
        raise ValueError("所选包含非网格物体：" + "、".join(non_meshes))
    unbound = [obj.name for obj in objects if not obj.data.get("eiem_section")]
    if unbound:
        raise ValueError("以下网格的来源绑定缺失：" + "、".join(unbound)
                         + "；保留原 Renderer 信息的副本可点击‘恢复来源绑定’")


def restore_mesh_source_binding(obj, scene=None):
    """Recover only source metadata, using the retained exact import identity.

    Replacing a Mesh data-block can lose its ID properties while its Object
    retains the original package/Prefab/Renderer. Mesh names and geometry do
    not decide ownership. Never copy another Mesh's controls or vertex data.
    """
    scene = scene or bpy.context.scene
    if obj is None or obj.type != "MESH":
        raise ValueError("请选择需要恢复来源绑定的网格")
    if obj.data.get("eiem_section"):
        raise ValueError(obj.name + " 已有来源绑定")
    keys = ("eiem_author_package", "eiem_prefab_path", "eiem_render_section",
            "eiem_render_asset")
    identity = tuple(str(obj.get(key, "")) for key in keys)
    if not all(identity):
        raise ValueError(obj.name + " 未保留完整原 Renderer 来源，需明确指定来源网格")
    candidates = [other for other in scene.objects
                  if other.type == "MESH" and other != obj
                  and other.data.get("eiem_section")
                  and tuple(str(other.get(key, "")) for key in keys) == identity]
    source_keys = ("eiem_section", "eiem_source", "eiem_asset", "eiem_target_path",
                   "eiem_target_asset", "eiem_coordinate_space")
    snapshots = {tuple(str(other.data.get(key, "")) for key in source_keys)
                 for other in candidates}
    if len(snapshots) != 1:
        raise ValueError(obj.name + " 没有唯一且一致的原 Renderer 来源绑定")
    source = candidates[0].data
    if (not source.get("eiem_source") or not source.get("eiem_asset")
            or not source.get("eiem_coordinate_space")
            or str(source.get("eiem_target_asset") or source.get("eiem_asset")) != identity[3]):
        raise ValueError(obj.name + " 的原 Renderer 与源 Mesh 声明不一致")
    values = {key: source[key] for key in source_keys if key in source}
    # Keep sparse UV/attribute channel semantics only when those exact mapped
    # channels still exist on the edited Mesh. Do not copy geometry baselines.
    uv_slots = parse_json_property(source, "author_uv_slots_json", [])
    if all(obj.data.uv_layers.get(slot.get("layer", "")) is not None
           and (not slot.get("zw") or obj.data.attributes.get(slot["zw"]) is not None)
           for slot in uv_slots):
        for key in ("author_uv_slots_json", "author_uv_dimensions_json", "eiem_uv_dimensions_json"):
            if key in source and key not in obj.data:
                values[key] = source[key]
    mapping = parse_json_property(source, "author_attribute_map_json", {})
    if all(obj.data.attributes.get(name) is not None
           and source.attributes.get(name) is not None
           and (obj.data.attributes[name].domain, obj.data.attributes[name].data_type)
               == (source.attributes[name].domain, source.attributes[name].data_type)
           for category in mapping.values() for name in category.values()):
        if "author_attribute_map_json" in source and "author_attribute_map_json" not in obj.data:
            values["author_attribute_map_json"] = source["author_attribute_map_json"]
    for key, value in values.items():
        if key in obj.data and obj.data[key] != value:
            raise ValueError(obj.name + " 已有字段与恢复来源冲突：" + key)
    for key, value in values.items():
        obj.data[key] = value
    return str(source["eiem_section"])


def create_switch_group(name, key, objects=(), scene=None):
    scene = scene or bpy.context.scene
    objects = list(objects)
    key = validate_switch_key(key)
    if objects:
        validate_switch_meshes(objects)
    root = next(
        (collection for collection in scene.collection.children
         if collection.get("eiem_switch_root")), None)
    if root is None:
        root = bpy.data.collections.new("EFF 切换")
        root["eiem_switch_root"] = True
        scene.collection.children.link(root)
    group = bpy.data.collections.new(name or "切换组")
    group["eiem_switch_group"] = True
    group["eiem_key"] = key
    root.children.link(group)
    for obj in objects:
        group.objects.link(obj)
    state_label = '款式' if objects else '状态'
    shown = add_switch_state(group, state_label + ' 1')
    if objects:
        capture_switch_state(group, shown)
    add_switch_state(group, state_label + ' 2')
    scene.eiem_switch_active = group
    return group


def delete_switch_group(group, scene=None, context=None):
    """Delete only the authoring group and snapshots; keep all Mesh objects."""
    scene = scene or bpy.context.scene
    context = context or bpy.context
    if not group or not group.get("eiem_switch_group"):
        raise ValueError("当前切换组不存在")
    from . import eiem_shortcut_ui
    eiem_shortcut_ui.remove_group_operations(scene, group)
    members = switch_members(group)
    restore_switch_preview(members, context)
    parents = [collection for collection in
               [scene.collection, *scene.collection.children_recursive]
               if group.name in collection.children]
    for state in list(switch_states(group)):
        bpy.data.collections.remove(state)
    bpy.data.collections.remove(group)
    scene.eiem_switch_active = None
    for parent in parents:
        if (parent != scene.collection and parent.get("eiem_switch_root")
                and not parent.children and not parent.objects):
            bpy.data.collections.remove(parent)


def mesh_source_identity(obj):
    asset = str(obj.get("eiem_render_asset", "") or obj.data.get(
        "eiem_target_asset", obj.data.get("eiem_asset", ""))).strip()
    source = str(obj.data.get(
        "eiem_target_path", "") or obj.data.get("eiem_source", ""))
    package = str(obj.get("eiem_author_package", ""))
    return (package.replace("\\", "/").lower(),
            source.replace("\\", "/").lower(), asset.lower())


def switch_definition(group):
    states = switch_states(group)
    if len(states) < 2:
        raise ValueError('切换组 %s 至少需要两个状态（允许空状态）' % group.name)
    defaults = [index for index, state in enumerate(states) if state.get('eiem_default')]
    if len(defaults) != 1:
        raise ValueError('请为切换组 %s 指定一个初始状态' % group.name)
    values = switch_state_values(group)
    key = validate_switch_key(group.get('eiem_key', ''))
    identity = author_identity(group, bpy.data.collections)
    imported = str(group.get('eiem_runtime_switch_variable', '') or '').strip()
    if imported and not re.fullmatch(r'\$[A-Za-z_][A-Za-z0-9_]*', imported):
        raise ValueError('切换组 %s 的 INI 变量名无效（须以 $ 开头且仅含字母/数字/下划线）：%s' % (group.name, imported))
    if imported and any(peer != group and str(peer.get('eiem_runtime_switch_variable', '') or '').strip() == imported
                        for peer in bpy.data.collections):
        raise ValueError('多个切换组使用同一个 INI 变量：' + imported)
    return group, states, values[defaults[0]], key, imported or '$switch_' + identity


def switch_record(definition):
    group, states, default, key, variable = definition
    return dict(variable=variable, label=group.name, key=key, stateCount=len(states),
                stateValues=switch_state_values(group), default=default)


def plan_switch_export(mesh_objects, scene=None, include_switches=True, target=None):
    """Plan exactly the selected objects; visibility is an explicit action."""
    scene = scene or bpy.context.scene
    selected = set(mesh_objects)
    if not selected:
        raise ValueError("No EFF mesh objects selected")
    if any(obj.type != "MESH" or (target is None and not obj.data.get("eiem_section"))
           for obj in selected):
        raise ValueError("所选包含未绑定 EFF 的网格")
    sources = {obj: mesh_source_identity(target if target is not None else obj) for obj in selected}
    hidden = {obj for obj in selected if obj.hide_render}
    for obj in selected:
        if not sources[obj][2]:
            raise ValueError("网格 %s 缺少原 Mesh 命中名称" % obj.name)
    groups = switch_groups(scene)
    memberships = {}
    for group in groups:
        for obj in switch_members(group):
            if obj in selected and obj not in hidden:
                memberships.setdefault(obj, []).append(group)
    used_groups = {
        group for owned_groups in memberships.values() for group in owned_groups
    }
    group_defs = []
    bindings = {}
    for group in groups:
        if group not in used_groups:
            continue
        if not include_switches:
            continue
        definition = switch_definition(group)
        _, states, _, _, variable = definition
        state_values = switch_state_values(group)
        group_defs.append(definition)
        for obj in switch_members(group):
            if obj not in selected or obj in hidden:
                continue
            visible = tuple(
                state_values[index]
                for index, state in enumerate(states)
                if obj in switch_meshes(state)
            )
            bindings.setdefault(obj, []).append({
                "variable": variable,
                "values": tuple(state_values),
                "visible": visible,
            })

    if not include_switches:
        # A static export has no runtime variables. If a Mesh belongs to
        # several groups, the last declared group owns its authored default
        # appearance, matching the deterministic initial precedence.
        for obj, owned_groups in memberships.items():
            if obj in hidden or not owned_groups:
                continue
            owner = owned_groups[-1]
            states = switch_states(owner)
            defaults = [index for index, state in enumerate(states)
                        if state.get("eiem_default")]
            if defaults and obj not in switch_meshes(states[defaults[0]]):
                hidden.add(obj)

    grouped = {}
    selectors = {}
    for obj in sorted(selected, key=lambda item: (sources[item], item.name)):
        identity = sources[obj]
        if identity[2] in selectors and selectors[identity[2]] != identity:
            raise ValueError(
                "同名 Mesh 来自不同源资源/作者包，不能安全合并："
                + identity[2])
        selectors[identity[2]] = identity
        grouped.setdefault(identity, []).append(obj)
    return {
        "objects": [obj for objects in grouped.values() for obj in objects],
        "sources": list(grouped.values()),
        "groups": group_defs,
        "bindings": bindings,
        "hidden": hidden,
    }


def plan_shape_controls(objects, include_hotkeys=True):
    declarations = []
    bindings = {}
    hotkeys = []
    shared = {}
    # Several authored parts can be merged into one replacement Mesh.  Their
    # Blender objects often carry the same Shape Key (for example one key on
    # body, cloth and accessories).  A control belongs to the merged source
    # channel, not to each part, so emit one variable and one slider for that
    # channel and reuse it in every part action.
    by_source_channel = {}
    hotkey_by_variable = {}
    for obj in objects:
        identity = obj.data.as_pointer()
        if identity not in shared:
            sync_new_shape_controls(obj)
            mesh_id = author_identity(obj.data, bpy.data.meshes)
            source_identity = mesh_source_identity(obj)
            actions = []
            used = set()
            for control in obj.data.eiem_shape_controls:
                if not control.enabled:
                    continue
                keys = obj.data.shape_keys
                key = keys.key_blocks.get(control.shape) if keys else None
                if (key is None or key == keys.reference_key
                        or key.name in used):
                    raise ValueError(
                        "%s 的形态键控制缺失、重复或指向 Basis：%s"
                        % (obj.name, control.shape))
                used.add(key.name)
                channel_name = shape_channel_name(obj, key)
                values = (
                    (key.value, key.slider_min, key.slider_max)
                    if control.automatic
                    else (control.default, control.minimum, control.maximum)
                )
                default, minimum, maximum = values
                if (not all(math.isfinite(value) for value in values)
                        or not minimum < maximum
                        or not minimum <= default <= maximum):
                    raise ValueError(
                        "形态键滑条的默认值或范围无效：" + key.name)
                if not control.identity:
                    control.identity = uuid.uuid4().hex[:16]
                label = (control.label or key.name).replace(
                    "\r", " ").replace("\n", " ")
                channel_key = (source_identity, channel_name)
                existing = by_source_channel.get(channel_key)
                raw_var = str(control.variable or '').strip()
                if raw_var and not re.fullmatch(r'\$[A-Za-z_][A-Za-z0-9_]*', raw_var):
                    raise ValueError(
                        '形态键 %s 的 INI 变量名无效（须以 $ 开头且仅含字母/数字/下划线）：%s'
                        % (key.name, raw_var))
                if existing is None:
                    variable = raw_var or ("$shape_%s_%s" % (mesh_id, control.identity))
                    control.variable = variable
                    existing = {
                        "variable": variable,
                        "label": label,
                        "values": values,
                    }
                    by_source_channel[channel_key] = existing
                    declarations.append((variable, label, *values))
                else:
                    variable = existing["variable"]
                    if raw_var and raw_var != variable:
                        raise ValueError(
                            "同一源 Mesh 的形态键 %s 绑定到不同运行时变量" % channel_name)
                    control.variable = variable
                    old_values = existing["values"]
                    if any(abs(float(left) - float(right)) > 1e-6
                           for left, right in zip(old_values, values)):
                        raise ValueError(
                            "同一源 Mesh 的形态键 %s 在不同部件上的滑条范围不一致"
                            % channel_name)
                actions.append("shape.%s=%s" % (channel_name, variable))
                if not include_hotkeys:
                    continue
                configured_hotkeys = [
                    ("增加", str(getattr(
                        control, "hotkey_increase", "")).strip(), maximum),
                    ("减少", str(getattr(
                        control, "hotkey_decrease", "")).strip(), minimum),
                ]
                if any(key_value for _, key_value, _ in configured_hotkeys):
                    speed = float(control.hotkey_speed)
                    if not math.isfinite(speed) or speed <= 0:
                        raise ValueError(
                            "形态键 %s 的变化速度必须大于 0" % key.name)
                for direction_label, hotkey, target in configured_hotkeys:
                    if not hotkey:
                        continue
                    hotkey_key = (variable, direction_label)
                    previous = hotkey_by_variable.get(hotkey_key)
                    if previous is not None:
                        if previous["key"] != validate_switch_key(hotkey):
                            raise ValueError(
                                "同一源 Mesh 的形态键 %s 在不同部件上使用了不同快捷键"
                                % channel_name)
                        continue
                    hotkeys.append({
                        "object": obj,
                        "shape": key.name,
                        "label": "%s：%s" % (direction_label, label),
                        "key": validate_switch_key(hotkey),
                        "variable": variable,
                        "type": "hold",
                        "speed": speed,
                        "target": target,
                    })
                    hotkey_by_variable[hotkey_key] = hotkeys[-1]
            shared[identity] = actions
        bindings[obj] = shared[identity]
    return declarations, bindings, hotkeys
