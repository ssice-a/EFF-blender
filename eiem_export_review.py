"""Validate the resolved package scope before publishing."""

from dataclasses import dataclass, field


@dataclass
class Review:
    issues: list = field(default_factory=list)

    def issue(self, group, subject, problem, fix, *, error=False):
        self.issues.append((group, subject, problem, fix, error))


def animation_clips(owner, property_name):
    return [clip for clip in getattr(owner, property_name, ()) if clip.enabled]


def inspect(addon, context, rigs, effects, physics, animation, mesh_plan, active_groups,
            include_switches, partial=False, animation_ids=None):
    import bpy

    review = Review()
    plan, _ = mesh_plan
    originals = {addon.mesh_export_template(view) for view in plan['objects'] if view not in plan['hidden']}
    materials, clips, bindings = set(), {}, {}
    shape_owners = set(originals)
    if animation is not None:
        shape_owners.update(animation.source_meshes)
        rigs |= {animation.target.find_armature()}
    rigs |= {obj.find_armature() for obj in originals}
    group_keys, part_ids, effect_ids = {}, {}, {}
    part_owners = addon.native_export.imported_part_owners(originals, bpy.data.collections)

    def key(label, value):
        if not value:
            return
        try:
            code, modifiers = addon.native_export.input_keys().key_chord(value)
            bindings.setdefault(code, {}).setdefault(modifiers, set()).add((label, value))
        except ValueError as exc:
            review.issue('控制', label, str(exc), '重新录入快捷键。', error=True)

    for obj in sorted(originals, key=lambda item: item.name):
        if part := addon.native_export.imported_part_id(obj, part_owners):
            part_ids.setdefault(part, []).append(obj.name)
        vertices = len(obj.data.vertices)
        used = {p.material_index for p in obj.data.polygons}
        if vertices >= 100_000:
            review.issue('网格', obj.name, f'{vertices:,} 个源顶点',
                         '核对顶点与 LOD 设置。')
        if not used:
            review.issue('网格', obj.name, '没有可导出的面', '添加面或移除此对象。', error=True)
        switches = {}
        for switch in obj.eiem_material_switches:
            slot = switch.slot_index
            if slot in switches or slot >= len(obj.material_slots):
                review.issue('材质', obj.name, f'材质切换槽 {slot} 重复或已不存在',
                             '在材质切换中修正目标槽。', error=True)
            switches[slot] = switch
        for index in sorted(used | set(range(len(obj.material_slots)))):
            mat = obj.material_slots[index].material if index < len(obj.material_slots) else None
            if index not in used:
                if mat:
                    review.issue('材质', f'{obj.name} / {mat.name}', f'材质槽 {index} 未被任何面使用',
                                 '需要它时给面分配该材质，或移除空槽。')
                continue
            if mat is None:
                review.issue('材质', obj.name, f'面引用空材质槽 {index}',
                             '给该槽分配来自 EFF 来源包的材质。', error=True)
                continue
            group = switches.get(index)
            if group:
                try:
                    definition = addon.material_switch_definition(group)
                    mats = addon.material_switch_export_options(definition, include_switches)
                    group_keys.setdefault(definition['identity'], []).append((obj.name, definition))
                except ValueError as exc:
                    review.issue('材质', f'{obj.name} / {mat.name}', str(exc),
                                 '在材质切换中修正槽位和选项。', error=True)
                    continue
            else:
                mats = [mat]
            materials.update(mats)
    for identity, owners in part_ids.items():
        if len(owners) > 1:
            review.issue('网格', '、'.join(owners), f'Part ID 重复（{identity}）',
                         '为复制对象分配独立 Part，或仅选择保留原 Part 的对象。', error=True)

    for material in sorted(materials, key=lambda item: item.name):
        if not all(addon.native_export.material_source_identity(material)):
            review.issue('材质', material.name, '缺少游戏来源路径或资产名',
                         '从完整 EFFSOURCE 重新导入该材质。', error=True)
        for clip in animation_clips(material, 'eiem_material_animations'):
            clips[clip.identity] = clip

    for owner in shape_owners:
        for clip in animation_clips(owner.data, 'eiem_shape_animations'):
            clips[clip.identity] = clip
        if include_switches and not partial:
            for control in owner.data.eiem_shape_controls:
                if control.enabled:
                    key(f'{owner.name} / {control.shape}', control.hotkey_increase)
                    key(f'{owner.name} / {control.shape}', control.hotkey_decrease)
    exported_effects = {selection.root for selection in effects}
    from . import eiem_effect_mounts
    for owner in (rigs | eiem_effect_mounts.dependencies(exported_effects)) - {None}:
        for clip in animation_clips(owner, 'eiem_bone_animations'):
            clips[clip.identity] = clip
    if animation_ids is not None:
        missing = animation_ids - clips.keys()
        if missing:
            groups = {clip.identity: clip for clip in addon.shape_animation.all_groups()}
            labels = {item.animation_id: item.name for item in context.scene.eiem_export_entries
                      if item.kind == 'ANIMATION'}
            for identity in sorted(missing):
                clip = groups.get(identity)
                if clip is None:
                    label = labels.get(identity) or identity
                    problem, fix = '动画已不存在', '在「Mod 包详细」里移除此旧列表项。'
                else:
                    label = clip.label or identity
                    if clip.enabled:
                        problem, fix = '列表缺少此动画的目标', '加入使用此动画的网格、骨架或特效。'
                    else:
                        problem, fix = '动画已停用', '在动画面板启用它，或从列表移除此项。'
                review.issue('动画', label, problem, fix, error=True)
        clips = {identity: clip for identity, clip in clips.items() if identity in animation_ids}
    for clip in sorted(clips.values(), key=lambda entry: (entry.label, entry.identity)):
        label = clip.label or clip.identity
        if include_switches and not (partial and not animation and not effects):
            key(label, clip.hotkey)
    for selection in effects:
        root = selection.root
        label = root.name
        identity = root.get('eff_effect_id')
        if identity:
            effect_ids.setdefault(identity, []).append(label)
        cfg = root.eff_effect
        if cfg.usage == addon.effect_editor.REPLACE_GAME_PREFAB:
            try:
                addon.effect_editor.validate_replacement_prefab_path(cfg.replacement_prefab)
            except ValueError as exc:
                review.issue('特效', label, str(exc), '填写目标游戏 Prefab 的逻辑路径。', error=True)
        elif not cfg.owner and not root.get('eff_effect_attachment'):
            review.issue('特效', label, '缺少挂载目标 Mesh',
                         '在特效挂载设置中选择原始 Mesh。', error=True)
        if include_switches:
            for item in cfg.toggle_keys:
                key(label, item.key)
    for identity, owners in effect_ids.items():
        if len(owners) > 1:
            review.issue('特效', '、'.join(owners), f'特效 ID 重复（{identity}）',
                         '通过特效编辑器创建独立的特效根对象。', error=True)

    for group in sorted(physics, key=lambda obj: obj.name):
        if group.eiem_physics.mesh_cloth:
            review.issue('物理', group.name, '当前导出不包含网格布料', '使用已支持的骨链物理。',
                         error=partial and not originals and not effects and animation is None)

    if include_switches and not (partial and not effects and animation is None):
        from . import eiem_shortcut_ui
        definitions = eiem_shortcut_ui.add_operation_groups(context.scene, plan['groups'], active_groups)
        actions = eiem_shortcut_ui.export_actions(
            context.scene, definitions, active_groups, animation_ids=animation_ids,
            effect_ids={obj.get('eff_effect_id') for obj in exported_effects}
            if animation_ids is not None else None)
        linked_materials = {row[3] for row in actions if row[2] == 'cycle'}
        if animation is not None:
            key(animation.target.name + ' / 追加模型', animation.visibility_key)
        for group in active_groups:
            value = group.get('eiem_key', '')
            key(group.name, value)
        available_effects = {obj.get('eff_effect_id') for obj in exported_effects}
        all_effects = eiem_shortcut_ui.effect_targets(context.scene)
        for action in actions:
            if len(action) == 5:
                key(action[3], action[0])
            if action[2] in ('show', 'hide') and action[3] not in available_effects:
                effect = all_effects.get(action[3])
                review.issue('特效', effect.name if effect else action[3], f'{action[0]} 引用的特效未纳入导出',
                             '选择其根对象或发射器，或更新快捷键中的引用。')
    else:
        linked_materials = set()
    for identity, users_by_id in group_keys.items():
        if len(users_by_id) > 1:
            review.issue('控制', '、'.join(name for name, _ in users_by_id), f'材质切换 ID 重复（{identity}）',
                         '为复制的对象重新创建材质切换组。', error=True)
        for name, definition in users_by_id:
            if include_switches and not partial:
                if identity not in linked_materials:
                    key(name, definition['key'])
    for options in bindings.values():
        pairs = sorted(options)
        for index, first in enumerate(pairs):
            for second in pairs[index + 1:]:
                if first & second not in (first, second):
                    continue
                users_text = ' / '.join(
                    f'{label}（{value}）' for label, value in sorted(options[first] | options[second]))
                review.issue('控制', users_text, '同一按键的修饰键范围重叠',
                             '检查是否希望一起触发。需要独立操作时换一个主键。')
    return review


def read_update_target(addon, destination, animation, effects, has_meshes, has_physics):
    exporter = addon.native_export
    marker = destination / 'mod.ini'
    if not marker.is_file():
        raise ValueError(f'{destination.name} 找不到已导出的 mod.ini。请恢复原目录或先完整导出。')
    previous = exporter.read_export_ini(marker.read_text(encoding='utf-8-sig'))
    script_version = previous.get('Mod', 'script_version', fallback='')
    expected = (previous.get('Mod', 'format', fallback=''),
                previous.get('Mod', 'assembly_version', fallback=''),
                previous.get('Mod', 'controls', fallback='ini'))
    if expected != ('3', '1', 'ini') or script_version not in (str(exporter.LATEST_INI_SCRIPT_VERSION), '3'):
        raise ValueError(f'{destination.name} 使用旧格式或旧版 INI 控制。请先完整导出。')
    mod_type = previous.get('Mod', 'type', fallback='')
    if mod_type not in ('', 'effect') or (mod_type == 'effect' and (has_meshes or animation or has_physics)):
        raise ValueError(f'{destination.name} 的 Mod 类型与当前选择不匹配。请选择对应的资源。')
    if mod_type == '' and effects and not has_meshes and not animation:
        raise ValueError('角色包的特效需要同时选择其关联网格。')
    from importlib import import_module
    format3 = import_module(exporter._nativepack_name() + '.author_format3')
    routes = exporter.export_update.replacement_routes(previous, format3)
    known = {target for rule in routes.values() for target in rule.values()}
    return previous, known


def limit_update_lods(addon, mesh_plan, known, animation, meshes):
    """Update the LODs already published for each selected object."""
    plan, targets = mesh_plan
    matching = [(target, members) for target, members in targets
                if addon.lod.mesh_export_target(target)[:2] in known]
    covered = {addon.mesh_export_template(obj) for _, members in matching for obj in members}
    missing = set(meshes) - covered
    if missing or (animation is not None and not matching):
        names = ', '.join(sorted(obj.name for obj in missing)) or animation.target.name
        raise ValueError(f'{names} 在目标 Mod 中没有可更新的命中。新增部件请完整导出。')
    views = {obj for _, members in matching for obj in members}
    return dict(plan, objects=[obj for obj in plan['objects'] if obj in views]), matching
