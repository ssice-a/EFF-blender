"""Merge selected Format 3 author resources with a previously published Mod."""

import hashlib
import os
from pathlib import Path
import re


def _parts(values):
    return {part.strip() for part in values.get('parts', '').split(',') if part.strip()}


def mesh_uses(ini):
    result = {}
    for section in ini.sections():
        if section.startswith('Part') and (mesh := ini[section].get('mesh')):
            result.setdefault(mesh, set()).add(section)
    return result


def replacement_routes(ini, format3):
    return {section: format3.mesh_lod_targets(ini[section], section)
            for section in ini.sections()
            if section.startswith('Replace') and not section.startswith('ReplaceEffect')}


def _part_family(part, identities):
    part = identities.get(part, part)
    return re.sub(r'_mat\d+$', '', part.split('_switch_', 1)[0])


def _match_parts(previous, incoming, format3, resource_ids):
    """A selected renderer may contain only one of the old replacement Parts."""
    old_routes = replacement_routes(previous, format3)
    private_parts = {public.removeprefix('Mesh_'): private.removeprefix('Mesh_')
                     for private, public in resource_ids.items()
                     if private.startswith(('Mesh_Part', 'Part'))}
    by_target = {}
    for rule, routes in old_routes.items():
        for target in routes.values():
            by_target.setdefault(target, set()).add(rule)
    selected = set()
    for rule, routes in replacement_routes(incoming, format3).items():
        matches = set.intersection(*(by_target.get(target, set()) for target in routes.values()))
        parts = _parts(incoming[rule])
        if parts:
            matches = {name for name in matches if parts <= _parts(previous[name])}
        if not parts and len(matches) == 1 and not _parts(previous[next(iter(matches))]):
            continue
        if not parts or len(matches) != 1:
            raise ValueError(f'[{rule}] 的命中对象或显隐结构已变化。请选齐资源后使用「导出所选 Mod」。')
        old_parts = _parts(previous[next(iter(matches))])
        replacement_family = {_part_family(part, private_parts) for part in parts}
        families = {p for p in old_parts if _part_family(p, private_parts) in replacement_family}
        if parts != families:
            missing = ', '.join(sorted(parts - old_parts or old_parts - parts))
            raise ValueError(f'[{rule}] 的 Part 标识或分片已变化（{missing}）。请选齐资源后使用「导出所选 Mod」。')
        selected.update(parts)
    return selected


_RESOURCE_PREFIXES = ('Mesh', 'Skeleton', 'Material', 'Texture', 'Resource',
                      'ShapeAnimation', 'EffectAttachment')
_CONTROL_NUMBERED = re.compile(r'^(Control|MaterialTrack|KeySwitch|EventSwitch|ActionShortcut|EventShortcut|RuleShortcut)(\d+)$')


def resource_paths(section, values):
    if not section.startswith(_RESOURCE_PREFIXES) or section.startswith(('MaterialTrack', 'MaterialAnimation')):
        return ()
    return tuple(values[key] for key in ('path', 'dds') if values.get(key))


def published_layout(destination, ini, identities):
    """Retain published filenames by resource ID, including names with numeric suffixes."""
    paths = {kind: {} for kind in ('meshes', 'materials', 'textures', 'skeletons', 'independent', 'reserved')}
    mesh_parts = mesh_uses(ini)
    paths['meshes'] = {
        mesh: ini[mesh]['path']
        for mesh in mesh_parts if mesh in ini and ini[mesh].get('path')}
    for section in ini.sections():
        row = ini[section]
        for path in resource_paths(section, row):
            _resource_file(destination, path)
            paths['reserved'][section + ':' + path] = path
        if section.startswith('Material') and not section.startswith(('MaterialTrack', 'MaterialAnimation')):
            kind, key = 'materials', 'path'
        elif section.startswith('Texture'):
            kind, key = 'textures', 'dds'
        elif section.startswith('Skeleton'):
            kind, key = 'skeletons', 'path'
        elif section.startswith('Mesh') and section not in mesh_parts:
            kind, key = 'independent', 'path'
        else:
            continue
        if row.get(key):
            identity = section.removeprefix('Skeleton') if kind == 'skeletons' else section
            paths[kind][identity] = row[key]
    for private, public in identities.items():
        for kind in ('materials', 'textures', 'independent'):
            if public in paths[kind]:
                paths[kind][private] = paths[kind][public]
    return paths


def reuse_published_dds(destination, previous, materials, textures, identities):
    """Keep the public ID and path of unchanged DDS inputs during updates."""
    if not textures:
        return set()

    # A declaration being updated by its owner may change this transaction.
    occupied = {identities.get(identity, identity) for identity in textures}
    candidates = {}
    for section in previous.sections():
        values = previous[section]
        if not section.startswith('Texture') or section in occupied or not values.get('dds'):
            continue
        if set(values) - {'dds', 'source.path', 'source.asset', 'linear', 'filter', 'wrap', 'aniso', 'mip_bias'}:
            continue
        if values.get('linear') not in ('true', 'false', '1', '0'):
            continue
        try:
            profile = (values['source.path'], values['source.asset'], values['linear'] in ('1', 'true'),
                       int(values.get('filter', 1)), int(values.get('wrap', 0)),
                       int(values.get('aniso', 1)), float(values.get('mip_bias', 0)))
        except (KeyError, ValueError):
            continue
        candidates.setdefault(profile, []).append((section, _resource_file(destination, values['dds'])))

    hashes, aliases = {}, {}
    for identity, texture in tuple(textures.items()):
        if not texture.get('ddsSourcePath') or identities.get(identity, identity) in previous:
            continue
        profile = (texture['sourcePath'], texture['sourceAsset'], texture['colorSpace'] == 0,
                   texture['filter'], texture['wrap'], texture['aniso'], texture['mipBias'])
        for section, path in candidates.get(profile, ()):
            if path not in hashes:
                hashes[path] = _dds_digest(path)
            if hashes[path] != texture['ddsHash']:
                continue
            aliases[identity] = section
            textures.setdefault(section, dict(texture, id=section, section=section))
            del textures[identity]
            break
    if aliases:
        for material in materials.values():
            for edit in material['textureEdits']:
                edit['texture'] = aliases.get(edit['texture'], edit['texture'])
    # Do not persist the byte-based aliases as writable resource IDs.
    # If an image is edited later, it must get a separate declaration.
    return set(aliases.values())


def _dds_digest(path):
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest().upper()


def _resource_file(root, relative):
    if (re.search(r'[\\:\x00-\x1f]', relative) or
            any(component in ('', '.', '..') for component in relative.split('/'))):
        raise ValueError(f'资源路径不规范（{relative}）。请恢复有效路径。')
    root = Path(root).resolve()
    path = (root / relative).resolve()
    if root not in path.parents:
        raise ValueError(f'资源路径超出 Mod 或命名不规范（{relative}）。请恢复有效路径。')
    actual = path.relative_to(root).as_posix()
    if (actual.casefold() != relative.casefold()) if os.name == 'nt' else (actual != relative):
        raise ValueError(f'资源路径超出 Mod 或命名不规范（{relative}）。请恢复有效路径。')
    return path


def _resource_conflict(section, path):
    return ValueError(f'[{section}] 的资源路径 {path} 已被其他资源使用。请调整资源名称后完整导出。')


def effect_author_attachment(root, ini, section, format_io, snapshots):
    values = ini[section]
    resource = ini[values['effect']] if values.get('effect') else values
    author = values.get('author') or resource.get('author')
    if not author:
        return {}
    if author not in snapshots:
        snapshots[author] = format_io.read_format3_effect_author_resource(
            _resource_file(root, ini[author]['path']), author)
    return format_io.effect_snapshot_attachment(snapshots[author], values)


def effect_resources(ini, section):
    root = ini[section].get('effect')
    if root not in ini:
        return set()
    bundles = [item.strip() for item in ini[root].get('bundles', '').split(',') if item.strip()]
    return {root, *bundles,
            *filter(None, (ini[section].get('author') or ini[root].get('author'),))}


def effect_layout(destination, ini, format_io):
    layouts, snapshots = {}, {}
    for section in ini.sections():
        if not section.startswith(('AttachEffect', 'ReplaceEffect')):
            continue
        identity = effect_author_attachment(destination, ini, section, format_io, snapshots).get('id')
        if not identity:
            continue
        effect_id = ini[section]['effect']
        resource = ini[effect_id]
        author = ini[section].get('author') or resource['author']
        bundle_ids = [key.strip() for key in resource.get('bundles', '').split(',') if key.strip()]
        if not bundle_ids and resource.get('path'):
            bundle_ids = [effect_id]
        # Published bundle order follows the native build; retain IDs when
        # editing an effect whose generated bundle hash changes.
        layouts[identity] = dict(
            attachment=section.removeprefix('AttachEffect').removeprefix('ReplaceEffect'),
            author=(author, ini[author]['path']),
            bundles=[(key, ini[key]['path']) for key in bundle_ids])
    return layouts


def merge(staging, destination, original_text, format3, exporter,
          *, changed_physics=(), preserve_controls=False, resource_ids=None, reused_dds=()):
    """Stage the complete merged package. The published directory stays read-only."""
    previous = exporter.read_export_ini(original_text)
    marker = staging / 'mod.ini'
    text = marker.read_text(encoding='utf-8-sig')
    incoming = exporter.read_export_ini(text)
    selected = _match_parts(previous, incoming, format3, resource_ids or {})
    raw = exporter._ini_sections(text)
    old = exporter._ini_sections(original_text)
    rows = dict(old)
    if not preserve_controls:
        for section in list(rows):
            if exporter.is_control_section(section) and section not in raw:
                rows.pop(section, None)
    claimed = {}
    for section in previous.sections():
        for path in resource_paths(section, previous[section]):
            _resource_file(destination, path)
            claimed.setdefault(path.casefold(), set()).add(section)

    incoming_effects = [s for s in raw if s.startswith(('AttachEffect', 'ReplaceEffect'))]
    incoming_snapshots, previous_snapshots = {}, {}
    for section in incoming_effects:
        current = effect_author_attachment(staging, incoming, section, exporter.format_io, incoming_snapshots)
        published = (effect_author_attachment(destination, previous, section, exporter.format_io, previous_snapshots)
                     if section in previous else {})
        if not published or current.get('id') != published.get('id'):
            raise ValueError(f'[{section}] 无法对应已导出的特效。请选齐资源后使用「导出所选 Mod」。')
        def members(row):
            return set(row.get('authorMounts', {}).get('attachments', (row['id'],)))
        if members(current) != members(published):
            raise ValueError(f'[{section}] 的骨骼挂载组已变化。请选齐资源后使用「导出所选 Mod」。')
    retained_effects = {s for s in old if s.startswith(('AttachEffect', 'ReplaceEffect'))} - set(incoming_effects)
    shared_effect_files = set().union(*(effect_resources(previous, section) for section in retained_effects))
    replaced_effect_files = set().union(*(effect_resources(previous, section) for section in incoming_effects))
    for section in replaced_effect_files - shared_effect_files - set(raw):
        rows.pop(section, None)

    incoming_paths = set()
    old_users = mesh_uses(previous)
    incoming_users = mesh_uses(incoming)
    mesh_metadata = {}
    def mesh_shape_names(root, path):
        key = root, path
        if key not in mesh_metadata:
            mesh_metadata[key] = exporter.format_io.read_format3_mesh_resource(
                _resource_file(root, path), metadata_only=True)['shape_names']
        return mesh_metadata[key]

    for section, content in raw.items():
        if section in reused_dds:
            continue
        before = previous[section] if section in previous else {}
        after = incoming[section]
        if section == 'Mod' or (preserve_controls and (section == 'Constants' or
                                                       exporter.is_control_section(section))):
            continue
        if preserve_controls and section in incoming_effects:
            if 'variable' in before:
                content = re.sub(r'(?m)^variable=.*$', lambda _: 'variable=' + before['variable'], content)
            else:
                content = re.sub(r'(?m)^variable=.*\r?\n?', '', content)
            rows[section] = content
            continue
        if section.startswith('Replace') and not section.startswith('ReplaceEffect'):
            continue
        if section.startswith('Part'):
            if section not in selected:
                raise ValueError(f'[{section}] 无法唯一对应原网格。请选齐资源后使用「导出所选 Mod」。')
            # Keep the published visibility, control bindings and source slots.
            old_mesh, new_mesh = before.get('mesh'), after.get('mesh')
            source_lines = old[section].splitlines(keepends=True)
            if old_mesh != new_mesh:
                if not old_mesh or not new_mesh or new_mesh in previous:
                    raise ValueError(f'[{section}] 无法唯一对应原网格。请选齐资源后使用「导出所选 Mod」。')
                if previous[old_mesh].get('skeleton') != incoming[new_mesh].get('skeleton'):
                    raise ValueError(f'[{section}] 的骨架绑定已变化。请选齐资源后使用「导出所选 Mod」。')
                if mesh_shape_names(destination, previous[old_mesh]['path']) != mesh_shape_names(
                        staging, incoming[new_mesh]['path']):
                    raise ValueError(f'[{section}] 的形态键通道已变化。请选齐关联网格后完整导出。')
                source_lines = [re.sub(r'^([ \t]*mesh[ \t]*=[ \t]*).*?(?=\r?$)', r'\g<1>' + new_mesh,
                                       line, flags=re.M) for line in source_lines]
            value = after.get('material')
            if value == before.get('material'):
                rows[section] = ''.join(source_lines)
                continue
            pattern = (r'^[ \t]*material[ \t]*=' if value and before.get('material') else
                       r'^[ \t]*material(?:_scope|_binding\.[^=]+)?[ \t]*=')
            lines = [line for line in source_lines if not re.match(pattern, line)]
            if value:
                lines.insert(1, 'material=' + value + '\n')
                if not before.get('material'):
                    scope = after.get('material_scope')
                    if scope in incoming and scope.startswith('SourceSlots'):
                        if scope in previous and dict(previous[scope]) != dict(incoming[scope]):
                            raise ValueError(f'[{section}] 的材质槽与已发布的 [{scope}] 冲突。请完整导出。')
                        rows[scope] = raw[scope]
                    lines[2:2] = [f'{key}={item}\n' for key, item in after.items()
                                  if key == 'material_scope' or key.startswith('material_binding.')]
            rows[section] = ''.join(lines)
            continue
        if section.startswith('SourceSlots'):
            continue
        if section == 'Constants':
            param_vars = {
                previous[s].get('variable', '').strip()
                for s in previous.sections()
                if s.startswith('Parameter') and previous[s].get('variable')
            }
            additions = [(k, v) for k, v in after.items()
                         if k not in before and k.removeprefix('persist ') not in before
                         and 'persist ' + k not in before
                         and k.removeprefix('persist ') not in param_vars]
            if additions:
                rows[section] = rows.get(section, '[Constants]\n').rstrip() + '\n' + ''.join(
                    f'{key}={value}\n' for key, value in additions)
            continue
        if section in previous and section in incoming_users:
            if before.get('skeleton') != after.get('skeleton'):
                raise ValueError(f'[{section}] 的骨架绑定已变化。请选齐资源后使用「导出所选 Mod」。')
            old_path, new_path = destination / before['path'], staging / after['path']
            if not exporter.same_export_bytes(new_path, old_path):
                if old_users.get(section, set()) - selected:
                    raise ValueError(f'[{section}] 同时被其他资源使用。请选齐资源后使用「导出所选 Mod」。')
                if mesh_shape_names(destination, before['path']) != mesh_shape_names(staging, after['path']):
                    raise ValueError(f'[{section}] 的形态键通道已变化。请选齐关联网格后完整导出。')
        if after.get('type') == 'physics' and section not in changed_physics:
            continue
        if preserve_controls and (
                section.startswith(('Animation', 'MaterialTrack', 'Control')) or
                after.get('type') in ('animation-samples', 'animation-clip')):
            continue
        for path in resource_paths(section, after):
            owners = claimed.get(path.casefold(), set()) - {section}
            source = _resource_file(staging, path)
            current = _resource_file(destination, path)
            if owners and (not current.is_file() or not source.is_file() or
                           not exporter.same_export_bytes(source, current)):
                raise _resource_conflict(section, path)
            if section in shared_effect_files and (dict(before) != dict(after) or
                                                   not exporter.same_export_bytes(source, current)):
                raise ValueError(f'[{section}] 由本次未选中的特效共用。请同时选择共用特效后更新。')
            incoming_paths.add(path.casefold())
        if section in old:
            if section.startswith('Texture') and before.get('dds') and after.get('dds') and all(
                    before.get(key) for key in ('source.path', 'source.asset')):
                # The shared DDS identity owns its established Unity template.
                # Exporting from a different consumer must not retarget it.
                for key in ('source.path', 'source.asset'):
                    content = re.sub(r'(?m)^' + re.escape(key) + r'=.*$',
                                     lambda _: f'{key}={before[key]}', content)
                after = dict(after, **{key: before[key] for key in ('source.path', 'source.asset')})
            if section.startswith('Skeleton') and preserve_controls:
                if dict(before) != dict(after) or not exporter.same_export_bytes(
                        staging / after['path'], destination / before['path']):
                    raise ValueError(f'[{section}] 的骨架或重定向已变化。请选齐关联资源后完整导出。')
            if section.startswith('Material') and not section.startswith(('MaterialTrack', 'MaterialAnimation')):
                old_path, new_path = before.get('path'), after.get('path')
                if old_path and new_path:
                    first = exporter.format_io.read_format3_material_resource(destination / old_path, section)
                    second = exporter.format_io.read_format3_material_resource(staging / new_path, section)
                    if (first['source'], first['_source_asset']) != (second['source'], second['_source_asset']):
                        raise ValueError(f'[{section}] 对应不同的来源材质。请为材质设置独立名称后完整导出。')
            if dict(before) == dict(after):
                continue
            if _CONTROL_NUMBERED.fullmatch(section) and incoming_effects:
                raise ValueError(f'[{section}] 已被其他按键或控制使用。请选齐资源后使用「导出所选 Mod」。')
        rows[section] = content

    if rows == old:
        marker.write_text(original_text, encoding='utf-8', newline='\n')
    else:
        leading = original_text[:original_text.index(next(iter(old.values())))]
        marker.write_text(leading + '\n\n'.join(value.rstrip('\n') for value in rows.values()) + '\n',
                          encoding='utf-8', newline='\n')
    final = exporter.read_export_ini(marker.read_text(encoding='utf-8'))
    for section in final.sections():
        for relative in resource_paths(section, final[section]):
            if relative.casefold() in incoming_paths:
                continue
            source = _resource_file(destination, relative)
            if not source.is_file():
                raise ValueError(f'[{section}] 缺少已发布的 {relative}。请选齐资源后重新导出。')
            target = staging / relative
            if target.is_file():
                target.unlink()
            target.parent.mkdir(parents=True, exist_ok=True)
            exporter._prepare_publication_file(source, target)
            incoming_paths.add(relative.casefold())

    # Trim candidate-only artifacts after the final declaration is known.
    retained = {'mod.ini'} | {path for section in final.sections() for path in resource_paths(section, final[section])}
    if os.name == 'nt':
        retained = {name.casefold() for name in retained}
    for path in staging.rglob('*'):
        if path.is_file():
            relative = path.relative_to(staging).as_posix()
            if (relative.casefold() if os.name == 'nt' else relative) not in retained:
                path.unlink()
