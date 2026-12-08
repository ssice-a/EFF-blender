"""Author operations and resolve their dependencies for EFF switch groups."""

import configparser
import re

import bpy
from bpy.props import CollectionProperty, EnumProperty, IntProperty, PointerProperty, StringProperty

if __package__:
    from . import eiem_blender_controls as controls, eiem_effect_editor as effects
else:
    import eiem_blender_controls as controls
    import eiem_effect_editor as effects

_animation = None


def canonical_key(value):
    try:
        return controls.validate_switch_key(value)
    except ValueError:
        return value


def effect_targets(scene):
    return {str(obj['eff_effect_id']): obj for obj in scene.objects
            if obj.get('eff_effect_document') and obj.get('eff_effect_id')
            and obj.eff_effect.enabled and obj.eff_effect.usage == effects.MESH_ATTACHMENT}


def material_targets(scene):
    return {row.identity: (obj, row) for obj in scene.objects if obj.type == 'MESH'
            for row in obj.eiem_material_switches}


def require_group(scene, name):
    group = next((group for group in controls.switch_groups(scene) if group.name == name), None)
    if group is None:
        raise ValueError('请先创建切换组，再添加操作')
    return group


class EFF_PG_shortcut_command(bpy.types.PropertyGroup):
    group: PointerProperty(type=bpy.types.Collection)
    state: PointerProperty(type=bpy.types.Collection,
        poll=lambda self, state: self.group is not None and state in controls.switch_states(self.group),
        description='仅在进入指定状态时执行；留空则每次触发都执行')
    key: StringProperty()  # Compatibility with key-only bindings saved by earlier builds.
    kind: StringProperty()
    target: StringProperty()
    scope: StringProperty(options={'HIDDEN'})
    trigger: EnumProperty(items=(('press', '按下／切换时', ''), ('release', '松开快捷键时', '')))
    animation: EnumProperty(items=(('play', '播放', ''), ('pause', '暂停', ''), ('stop', '停止', '')))
    effect: EnumProperty(items=(('show', '显示', ''), ('hide', '隐藏', '')))


def add_operation(scene, group, kind, target):
    existing = next((item for item in scene.eiem_shortcut_commands
                     if item.group == group and item.kind == kind and item.target == target
                     and item.trigger == 'press' and item.state is None), None)
    if existing is not None:
        return existing
    item = scene.eiem_shortcut_commands.add()
    item.group, item.kind, item.target = group, kind, target
    return item


def legacy_owner(item, groups):
    if item.group or not item.key or item.scope:
        return item.group
    owners = [group for group in groups if canonical_key(group.get('eiem_key', '')) == canonical_key(item.key)]
    return owners[0] if len(owners) == 1 else None


def export_actions(scene, switch_defs=(), active_groups=(), *, animation_ids=None, effect_ids=None):
    """Resolve the owning switch's key and runtime variable after export selection."""
    variables = {group: variable for group, _, _, _, variable in switch_defs}
    active = set(active_groups) | variables.keys()
    groups = controls.switch_groups(scene)
    disabled = {clip.identity for clip in _animation.all_groups(scene) if not clip.enabled}
    rows = []
    for item in scene.eiem_shortcut_commands:
        if item.kind == 'ANIMATION' and (item.target in disabled or
                (animation_ids is not None and item.target not in animation_ids)):
            continue
        if item.kind == 'EFFECT' and effect_ids is not None and item.target not in effect_ids:
            continue
        group = legacy_owner(item, groups)
        verb = {'ANIMATION': item.animation, 'EFFECT': item.effect, 'MATERIAL': 'cycle'}[item.kind]
        if group:
            if group in active:
                variable = variables.get(group, '')
                state_value = None
                if item.state:
                    if item.state not in controls.switch_states(group):
                        raise ValueError(group.name + ' 的操作引用了组外状态')
                    state_value = int(item.state['eiem_state_value'])
                rows.append((group['eiem_key'], item.trigger, verb, item.target,
                             item.scope, variable, state_value, group.name))
        elif item.key:
            rows.append((item.key, item.trigger, verb, item.target, item.scope))
    return rows


def select_groups(scene, meshes, rigs, effect_roots, *, animation_ids=None):
    from . import eiem_effect_mounts

    selected = {obj for obj in meshes if not obj.hide_render}
    groups = controls.switch_groups(scene)
    targets = {'EFFECT': {root.get('eff_effect_id') for root in effect_roots},
               'ANIMATION': set(), 'MATERIAL': set()}
    for obj in selected:
        targets['ANIMATION'].update(clip.identity for clip in obj.data.eiem_shape_animations if clip.enabled)
        targets['MATERIAL'].update(row.identity for row in obj.eiem_material_switches)
        for material in _animation.object_materials(obj):
            targets['ANIMATION'].update(clip.identity for clip in material.eiem_material_animations if clip.enabled)
    owners = set(rigs) | {obj.find_armature() for obj in selected} | eiem_effect_mounts.dependencies(effect_roots)
    for obj in owners - {None}:
        targets['ANIMATION'].update(clip.identity for clip in obj.eiem_bone_animations if clip.enabled)
    if animation_ids is not None:
        targets['ANIMATION'].intersection_update(animation_ids)

    active = {group for group in groups if selected.intersection(controls.switch_members(group))}
    for item in scene.eiem_shortcut_commands:
        group = legacy_owner(item, groups)
        if group and not controls.switch_members(group) and item.target in targets.get(item.kind, ()):
            active.add(group)
    return [group for group in groups if group in active]


def referenced_effects(scene, active_groups):
    groups = controls.switch_groups(scene)
    needed = {item.target for item in scene.eiem_shortcut_commands
              if item.kind == 'EFFECT' and legacy_owner(item, groups) in active_groups}
    return [obj for identity, obj in effect_targets(scene).items() if identity in needed]


def add_operation_groups(scene, switch_defs, active_groups):
    defined = {row[0] for row in switch_defs}
    groups = controls.switch_groups(scene)
    stateful = {legacy_owner(item, groups) for item in scene.eiem_shortcut_commands if item.state}
    return [*switch_defs, *(controls.switch_definition(group) for group in active_groups
                            if group in stateful and group not in defined)]


def remove_group_operations(scene, group):
    groups = controls.switch_groups(scene)
    items = scene.eiem_shortcut_commands
    for index in reversed(range(len(items))):
        if legacy_owner(items[index], groups) == group:
            items.remove(index)


class EFF_OT_shortcut_command(bpy.types.Operator):
    bl_idname = 'eiem.shortcut_command'
    bl_label = '编辑切换操作'
    bl_options = {'UNDO', 'INTERNAL'}

    kind: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    target: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    key: StringProperty(options={'HIDDEN', 'SKIP_SAVE'})
    index: IntProperty(default=-1, options={'HIDDEN', 'SKIP_SAVE'})
    move: IntProperty(default=0, min=-1, max=1, options={'HIDDEN', 'SKIP_SAVE'})

    def execute(self, context):
        scene = context.scene
        group = scene.eiem_switch_active
        items = scene.eiem_shortcut_commands
        groups = controls.switch_groups(scene)
        if self.target:
            if group not in groups:
                return {'CANCELLED'}
            if self.kind == 'ANIMATION':
                choices = {clip.identity for clip in _animation.all_groups(scene) if clip.enabled}
            elif self.kind == 'EFFECT':
                choices = effect_targets(scene)
            elif self.kind == 'MATERIAL':
                choices = material_targets(scene)
            else:
                choices = ()
            if self.target not in choices:
                self.report({'ERROR'}, '切换组或操作目标已不存在')
                return {'CANCELLED'}
            add_operation(scene, group, self.kind, self.target)
        elif 0 <= self.index < len(items):
            item = items[self.index]
            owner = legacy_owner(item, groups)
            if (owner != group and owner is not None) or (owner is None and item.key != self.key):
                return {'CANCELLED'}
            if self.move:
                indices = [i for i, other in enumerate(items) if other.trigger == item.trigger
                           and (legacy_owner(other, groups) == owner if owner else other.key == item.key)]
                destination = indices.index(self.index) + self.move
                if 0 <= destination < len(indices):
                    items.move(self.index, indices[destination])
            else:
                items.remove(self.index)
        else:
            return {'CANCELLED'}
        return {'FINISHED'}


class EFF_MT_switch_animations(bpy.types.Menu):
    bl_idname = 'EFF_MT_switch_animations'
    bl_label = '添加动画'

    def draw(self, context):
        found = False
        for clip in _animation.all_groups(context.scene):
            if clip.enabled:
                found = True
                op = self.layout.operator('eiem.shortcut_command', text=clip.label, icon='ACTION')
                op.kind, op.target = 'ANIMATION', clip.identity
        if not found:
            self.layout.label(text='请先在「动画」中加入并启用动画')


class EFF_MT_switch_effects(bpy.types.Menu):
    bl_idname = 'EFF_MT_switch_effects'
    bl_label = '添加挂载特效'

    def draw(self, context):
        roots = effect_targets(context.scene)
        if not roots:
            self.layout.label(text='当前场景没有可导出的挂载特效')
        for identity, root in sorted(roots.items(), key=lambda item: item[1].name.casefold()):
            op = self.layout.operator('eiem.shortcut_command', text=root.name)
            op.kind, op.target = 'EFFECT', identity


class EFF_MT_switch_materials(bpy.types.Menu):
    bl_idname = 'EFF_MT_switch_materials'
    bl_label = '添加材质切换'

    def draw(self, context):
        targets = material_targets(context.scene)
        if not targets:
            self.layout.label(text='请先在材质面板设置材质选项')
        for identity, (obj, material) in targets.items():
            op = self.layout.operator('eiem.shortcut_command', text=obj.name + ' · ' + material.label)
            op.kind, op.target = 'MATERIAL', identity


def draw_operations(layout, context, group):
    scene = context.scene
    groups = controls.switch_groups(scene)
    rows = [(i, item) for i, item in enumerate(scene.eiem_shortcut_commands)
            if legacy_owner(item, groups) == group]
    buttons = layout.row(align=True)
    buttons.menu(EFF_MT_switch_animations.bl_idname, icon='ACTION')
    buttons.menu(EFF_MT_switch_effects.bl_idname, icon='PARTICLES')
    buttons.menu(EFF_MT_switch_materials.bl_idname, icon='MATERIAL')
    if not rows:
        return
    clips = {clip.identity: clip for clip in _animation.all_groups(scene)}
    roots = effect_targets(scene)
    materials = material_targets(scene)
    for trigger, heading in (('press', '按下快捷键或切换状态时'), ('release', '松开快捷键时')):
        matching = [(index, item) for index, item in rows if item.trigger == trigger]
        if not matching:
            continue
        box = layout.box()
        box.label(text=heading)
        for offset, (index, item) in enumerate(matching):
            clip = clips.get(item.target) if item.kind == 'ANIMATION' else None
            root = roots.get(item.target) if item.kind == 'EFFECT' else None
            material = materials.get(item.target) if item.kind == 'MATERIAL' else None
            label = clip.label if clip else root.name if root else material[1].label if material else '操作目标缺失'
            row = box.row(align=True)
            row.label(text=label + '（停用）' if clip and not clip.enabled else label)
            if item.kind == 'MATERIAL':
                row.label(text='循环')
            else:
                row.prop(item, 'animation' if item.kind == 'ANIMATION' else 'effect', text='')
            row.prop(item, 'trigger', text='')
            for direction, icon in ((-1, 'TRIA_UP'), (1, 'TRIA_DOWN')):
                arrow = row.row(align=True)
                arrow.enabled = 0 <= offset + direction < len(matching)
                op = arrow.operator('eiem.shortcut_command', text='', icon=icon)
                op.index, op.move = index, direction
            row.operator('eiem.shortcut_command', text='', icon='X').index = index
            box.prop_search(item, 'state', group, 'children', text='状态（留空表示全部）')



def _restore_command(line, animation_ids, effect_ids, material_ids):
    clip = re.fullmatch(r'(play|pause|stop)\s+([A-Za-z0-9_.-]+)', line.strip())
    effect = re.fullmatch(r'(\$[A-Za-z_][A-Za-z0-9_]*)\s*=\s*([01])', line.strip())
    if clip and clip[2] in animation_ids:
        return 'ANIMATION', animation_ids[clip[2]], clip[1]
    if effect and effect[1] in effect_ids:
        return 'EFFECT', effect_ids[effect[1]], 'show' if effect[2] == '1' else 'hide'
    material = re.fullmatch(r'(\$[A-Za-z_][A-Za-z0-9_]*) = \(\1 \+ 1\) % ([0-9]+)', line.strip())
    if material and material[1] in material_ids:
        candidate = material_ids[material[1]]
        if not candidate['binding'] and int(material[2]) == len(candidate['options']):
            return 'MATERIAL', candidate['identity'], 'cycle'
    return None


def _restore_rows(code, variable, animation_ids, effect_ids, material_ids, event_value=False):
    lines = [line.strip() for line in code.splitlines() if line.strip()]
    rows = []
    index = 0
    while index < len(lines):
        value = None
        line = lines[index]
        if variable and line.startswith('if '):
            guard = re.fullmatch(r'if ' + re.escape('event.new' if event_value else variable) + r' == ([0-9]+)', line)
            if not guard or index + 2 >= len(lines) or lines[index + 2] != 'endif':
                return []
            value, line = int(guard[1]), lines[index + 1]
            index += 2
        command = _restore_command(line, animation_ids, effect_ids, material_ids)
        if command is None:
            return []
        rows.append((*command, value))
        index += 1
    return rows


def _visibility_states(saved, meshes, variable, values):
    from .eiem_controls_import import _expression_variables, split_switch_visibility

    members = {}
    expressions = []
    for name, slots in saved['visibility'].items():
        obj = meshes[name]
        for slot, expression in slots.items():
            visible = None
            if variable in _expression_variables(expression):
                split = split_switch_visibility(expression, variable, values)
                if split is None:
                    return None
                visible, remainder = split
                expressions.append((slots, slot, remainder))
            if obj in members and members[obj] != visible:
                return None
            members[obj] = visible
    return {obj: visible for obj, visible in members.items() if visible is not None}, expressions


def _cycle_switch_plans(parser, source, saved, animation_ids, effect_ids, material_ids, meshes):
    claimed = set()
    for binding in list(saved['bindings']):
        variable = binding['variable']
        if binding['type'] != 'cycle' or not re.fullmatch(r'\$switch(?:_[0-9a-z]+)?', variable):
            continue
        parameter = 'Parameter_' + variable[1:]
        v1 = saved.get('script_version', 0) >= 1 and parameter in parser
        values = binding['values']
        default = saved['defaults'].get(variable)
        if v1 and (set(parser[parameter]) != {'variable', 'type', 'default', 'min', 'max', 'persist'}
                   or parser[parameter]['variable'] != variable or parser[parameter]['type'] != 'int'
                   or float(parser[parameter]['min']) != min(values)
                   or float(parser[parameter]['max']) != max(values)
                   or parser[parameter]['persist'] != 'true'):
            continue
        reference = re.compile(re.escape(variable) + r'(?![\w.])')
        if binding['speed'] != 1 or (not v1 and (variable in saved['controls'] or variable not in saved['persistent'])):
            continue
        if sum(row['variable'] == variable for row in saved['bindings']) != 1:
            continue
        label, key = binding['label'], canonical_key(binding['key'])
        events = []
        rules = [name for name in parser.sections() if re.fullmatch(r'RuleShortcut[0-9]+', name)
                 and dict(parser[name]) == {'on': f'parameter.changed({variable})',
                                             'do': 'call ' + name.replace('Rule', 'Action', 1)}]
        if len(rules) > 1:
            continue
        if rules:
            rule = rules[0]
            action = rule.replace('Rule', 'Action', 1)
            if (action not in parser or set(parser[action]) != {'code', 'label'}
                    or parser[action]['label'] != label):
                continue
            events.append((rule, action, 'press'))
        v1_rule = 'RuleShortcut_' + variable[1:]
        if v1 and v1_rule in parser:
            if (rules or set(parser[v1_rule]) != {'on', 'do'}
                    or parser[v1_rule]['on'] != f'parameter.changed({variable})'):
                continue
            events.append((v1_rule, v1_rule, 'press'))
        for name in parser.sections():
            match = re.fullmatch(r'EventSwitch([0-9]+)', name)
            if not match:
                continue
            event, target = parser[name], 'ActionShortcut' + match[1]
            if (set(event) == {'key', 'trigger', 'action'} and canonical_key(event['key']) == key
                    and event['trigger'] == 'release' and event['action'] == target and target in parser
                    and parser[target].get('label') == label and set(parser[target]) == {'code', 'label'}):
                events.append((name, target, 'release'))
        if (not events and not v1) or (any(trigger == 'release' for _, _, trigger in events)
                          and sum(row['type'] == 'cycle' and row['label'] == label
                                  and canonical_key(row['key']) == key for row in saved['bindings']) != 1):
            continue
        sections = {name for event, target, _ in events for name in (event, target)}
        if v1:
            sections.add(parameter)
        if sections & claimed or any(
                (not v1 and reference.search(raw)) or any(_section_reference(target).search(raw) for _, target, _ in events)
                for name, raw in source.items() if name not in sections):
            continue
        if len(values) < 2 or default not in values or any(value < 0 or not float(value).is_integer() for value in values):
            continue
        if _visibility_states(saved, meshes, variable, values) is None:
            continue
        commands = [(_restore_rows(parser[target]['do' if target == v1_rule else 'code'], variable,
                                   animation_ids, effect_ids, material_ids, target == v1_rule), trigger)
                    for _, target, trigger in events]
        if any(not rows or any(value is not None and value not in values for *_, value in rows)
               for rows, _ in commands):
            continue
        claimed.update(sections)
        yield binding, sections, commands


def _section_reference(name):
    return re.compile(r'(?<![\w.-])' + re.escape(name) + r'(?![\w.-])')


def _apply_cycle_switches(scene, plans, saved, meshes, scope):
    for binding, _, commands in plans:
        variable, values = binding['variable'], binding['values']
        default = saved['defaults'][variable]
        members, expressions = _visibility_states(saved, meshes, variable, values)
        label, key = binding['label'], canonical_key(binding['key'])
        group = controls.create_switch_group(label, key, scene=scene)
        group['eiem_import_id'] = scope
        if saved.get('script_version', 0) >= 1:
            group['eiem_runtime_switch_variable'] = variable
        states = controls.switch_states(group)
        for index in range(len(states), len(values)):
            states.append(controls.add_switch_state(group, '状态 %d' % (index + 1)))
        states = dict(zip(map(int, values), states))
        for value, state in states.items():
            state['eiem_state_value'] = value
        for obj, visible in members.items():
            group.objects.link(obj)
            for value in visible:
                states[value].objects.link(obj)
        for slots, slot, remainder in expressions:
            if remainder is None:
                slots.pop(slot)
            else:
                slots[slot] = remainder
        controls.set_switch_default(group, states[int(default)])
        for rows, trigger in commands:
            for kind, target, verb, value in rows:
                item = scene.eiem_shortcut_commands.add()
                item.group, item.kind, item.target, item.trigger = group, kind, target, trigger
                item.state = states.get(value)
                item.scope = scope
                if kind in ('ANIMATION', 'EFFECT'):
                    setattr(item, kind.lower(), verb)
        saved['defaults'].pop(variable)
        saved['controls'].pop(variable, None)
        saved['persistent'] = [item for item in saved['persistent'] if item != variable]
        saved['bindings'] = [item for item in saved['bindings'] if item['variable'] != variable]


def _event_switch_plans(parser, source, animation_ids, effect_ids, material_ids):
    for name in parser.sections():
        if not re.fullmatch(r'EventShortcut[0-9]+', name):
            continue
        event = parser[name]
        action = 'Action' + name.removeprefix('Event')
        if (set(event) != {'key', 'trigger', 'action'} or event['action'] != action
                or event['trigger'] not in {'press', 'release'}
                or action not in parser or 'code' not in parser[action]
                or set(parser[action]) - {'code', 'label', 'public'}):
            continue
        reference = _section_reference(action)
        if any(reference.search(value) for key, value in source.items() if key not in (name, action)):
            continue
        commands = _restore_rows(parser[action]['code'], '', animation_ids, effect_ids, material_ids)
        if commands:
            yield (name, action), commands


def restore_actions(scene, source, animation_ids, effect_ids, scope, saved, meshes, material_ids):
    """Edit exported shortcut lists in Blender and preserve other INI verbatim."""
    parser = configparser.ConfigParser(interpolation=None, delimiters=('=',))
    parser.optionxform = str
    parser.read_string('\n'.join(source.values()))
    while True:
        cycles = list(_cycle_switch_plans(parser, source, saved, animation_ids, effect_ids, material_ids, meshes))
        events = list(_event_switch_plans(parser, source, animation_ids, effect_ids, material_ids))
        consumed = {name for _, sections, _ in cycles for name in sections}
        consumed.update(name for sections, _ in events for name in sections)
        remaining = {name: raw for name, raw in source.items() if name not in consumed}
        remaining_variables = {variable for raw in remaining.values()
                               for variable in re.findall(r'\$[A-Za-z_][A-Za-z0-9_]*', raw)}
        conflicts = material_ids.keys() & remaining_variables
        if not conflicts:
            break
        for variable in conflicts:
            del material_ids[variable]
    _apply_cycle_switches(scene, cycles, saved, meshes, scope)
    restored_groups = {}
    for (name, action), commands in events:
        event = parser[name]
        group = None
        if 'label' in parser[action] or parser[action].get('public') == 'true':
            label = parser[action].get('label', '切换 ' + event['key'])
            group_key = (label, canonical_key(event['key']))
            group = restored_groups.get(group_key)
            if group is None:
                group = controls.create_switch_group(*group_key, scene=scene)
                group['eiem_import_id'] = scope
                restored_groups[group_key] = group
        for kind, target, verb, _ in commands:
            item = scene.eiem_shortcut_commands.add()
            item.group = group
            item.key, item.trigger = ('' if group else canonical_key(event['key'])), event['trigger']
            item.kind, item.target, item.scope = kind, target, scope
            if kind in ('ANIMATION', 'EFFECT'):
                setattr(item, kind.lower(), verb)
    return remaining



classes = (EFF_PG_shortcut_command, EFF_OT_shortcut_command, EFF_MT_switch_animations,
           EFF_MT_switch_effects, EFF_MT_switch_materials)


def register(animation):
    global _animation
    _animation = animation
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.eiem_shortcut_commands = CollectionProperty(type=EFF_PG_shortcut_command)


def unregister():
    del bpy.types.Scene.eiem_shortcut_commands
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
