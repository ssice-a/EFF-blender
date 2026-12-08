"""Publish standalone effect-only Format 3 Mods."""
from pathlib import Path
import tempfile


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _valid_prefab_path(value):
    path = str(value or '').strip()
    return (path.startswith('assets/') and path.endswith('.prefab') and
            '\\' not in path and all(part not in ('', '.', '..')
                                     for part in path.split('/')))


def write_effect_directory(staging, mod_id, effects, author_format3,
                           read_native_build, format_io, animation_library=None,
                           shortcut_actions=(), switches=(), prepare_controls=None, *,
                           existing_paths=None, published_ids=None, reserved_ids=(), existing_effects=None):
    """Write and validate a complete standalone effect-only package."""
    staging = Path(staging).resolve()
    _require(staging.is_dir(), '特效 Mod 暂存目录不存在')
    _require(effects, '请选择至少一个特效')
    package_effects = []
    author_files = {}
    identities = set()
    author_names = set()
    # Resource assembly is shared with model Mods; effect logic owns references,
    # never a private copy of meshes, materials or texture pixels.
    from . import eiem_effect_author_resources, eiem_native_export
    extra_resources = eiem_effect_author_resources.merge_resource_sets(effects)
    author_files.update(eiem_effect_author_resources.encode_author_snapshots(
        [effect for effect in effects if '_authorEdit' in effect], author_format3.identifier))
    for source in effects:
        effect = dict(source)
        effect_id = str(effect.get('id', '')).strip()
        _require(effect_id, '特效缺少稳定 ID')
        mode = effect.get('mode', 'mesh_attachment')
        _require(mode in ('mesh_attachment', 'replace_game_prefab'),
                 '特效用途值无效：' + str(mode))
        if mode == 'replace_game_prefab':
            target = effect.get('replacementPrefab', '')
            _require(_valid_prefab_path(target),
                     '替换游戏特效时必须指定规范的 assets/.../*.prefab 逻辑路径')
            effect.update(targetPrefab=target, rendererPath='', targetPath='',
                          targetAsset='', bones=[], part='', bone='')
        identity = author_format3.identifier(effect_id)
        _require(identity and identity not in identities,
                 '特效 ID 为空或重复：' + effect_id)
        identities.add(identity)
        author_name = identity + '.effeffect'
        _require(author_name not in author_names,
                 '特效作者快照文件名冲突：' + author_name)
        author_names.add(author_name)

        if '_authorMount' not in effect:
            author_data = effect.pop('_authorData', None)
            _require(isinstance(author_data, (bytes, bytearray)) and author_data,
                     '特效缺少可编辑作者快照：' + effect_id)
            snapshot = format_io.decode_format3_effect_snapshot(bytes(author_data))
            saved_attachment = snapshot.get('attachment', {})
            _require(str(saved_attachment.get('id', '')) == effect_id,
                     '特效作者快照 ID 与运行时挂载不一致：' + effect_id)
            if mode == 'replace_game_prefab':
                _require(saved_attachment.get('mode') == mode and
                         saved_attachment.get('replacementPrefab') == effect['replacementPrefab'],
                         '特效作者快照替换目标不一致：' + effect_id)
            else:
                for field in ('targetPrefab', 'rendererPath', 'targetPath', 'targetAsset'):
                    _require(saved_attachment.get(field, '') == effect.get(field, ''),
                             '特效作者快照来源证明不一致：' + effect_id + '/' + field)
            author_files[author_name] = bytes(author_data)

        native = effect.pop('_native', None) or effect.get('native')
        if native is None:
            build = effect.get('build')
            _require(build, '特效尚未构建：' + effect_id)
            native = read_native_build(build)
        _require(isinstance(native, dict) and native.get('bundles'),
                 '特效原生构建结果为空：' + effect_id)
        key = str(native.get('key', ''))
        _require(key and author_format3.identifier(key) == key,
                 '特效原生资源 ID 无效：' + effect_id)

        # An effect-only Mod resolves its exact source PFB/Renderer at runtime;
        # it must not depend on a Part supplied by a character replacement.
        effect['part'] = ''
        effect['native'] = native
        package_effects.append(effect)

    written = author_format3.write_format3_directory(
        staging, mod_id, [], {}, [], [], switches, [], package_effects,
        author_files=author_files, mod_type='effect', extra_resources=extra_resources,
        animation_library=animation_library, shortcut_actions=shortcut_actions,
        script_version=eiem_native_export.LATEST_INI_SCRIPT_VERSION,
        existing_paths=existing_paths, published_ids=published_ids, reserved_ids=reserved_ids,
        existing_effects=existing_effects)
    eiem_effect_author_resources.finalize_author_resources(staging, effects, written)
    if prepare_controls:
        prepare_controls(staging)
    manifest = author_format3.read_format3_directory(staging, animation_library)
    _require(manifest.get('modType') == 'effect',
             'Format 3 writer did not produce an effect-only Mod')
    manifest['_resourceLocations'] = written['_resourceLocations']
    return manifest


def publish(destination, effects, shortcut_actions=(), switches=(), scene=None, *,
            partial=False, changes=None):
    """Build a validated candidate and transactionally publish it."""
    from . import eiem_format, eiem_native_export, eiem_shared_resources

    destination = Path(destination).resolve()
    _require(destination.name, '特效 Mod 输出路径无效')
    sources = {Path(row['_source']).resolve() for row in effects if row.get('_source')}
    _require(all(destination != source and source not in destination.parents and
                 destination not in source.parents
                 for source in sources), '不能将特效 Mod 写入 .efffx 来源目录')

    modules, _ = eiem_native_export.pack_modules()
    author_format3 = modules['author_format3']
    read_native_build = modules['effect_native'].read_native_build
    animation_library = eiem_shared_resources.native_tool_file('eff_author_assets.dll')
    destination.parent.mkdir(parents=True, exist_ok=True)
    mod_id = destination.name
    previous = eiem_native_export.publication_inventory(destination)
    if partial:
        _require(previous is not None, '目标目录中没有已导出的 mod.ini。请先导出所选 Mod。')
    if previous is not None:
        _require(previous.get('modType') == 'effect',
                 '输出目录是角色 Mod：%s；请通过角色的完整 Format 3 导出更新特效' % destination)
        mod_id = previous['modId']
    header = None
    original = ''
    if previous:
        original = (destination / 'mod.ini').read_text(encoding='utf-8-sig')
        header = eiem_native_export.read_export_ini(original)
    if partial:
        _require(header.get('Mod', 'script_version', fallback='') ==
                 str(eiem_native_export.LATEST_INI_SCRIPT_VERSION),
                 '目标特效 Mod 使用旧版语法。请先重新导出所选 Mod。')
    history, identities = eiem_native_export.export_resource_ids(scene, destination, header if partial else None)
    mod_id = author_format3.identifier(mod_id)
    for manifest in destination.parent.rglob('mod.ini'):
        if manifest.parent.resolve() == destination:
            continue
        try:
            ini = author_format3.configparser.ConfigParser(
                interpolation=None, delimiters=('=',), strict=True)
            ini.optionxform = str
            with manifest.open(encoding='utf-8-sig') as stream:
                ini.read_file(stream)
            sibling_id = ini.get('Mod', 'id', fallback='')
        except (OSError, author_format3.configparser.Error):
            continue
        if sibling_id == mod_id:
            raise ValueError('已有 Mod 使用相同 ID：' + mod_id)

    import contextlib
    author_source = modules.get('author_source')
    with contextlib.ExitStack() as locks:
        if author_source is not None:
            for source in sorted(sources, key=lambda p: str(p).casefold()):
                locks.enter_context(author_source.source_read_lock(source))
        with tempfile.TemporaryDirectory(prefix='.' + destination.name + '.effect-',
                                         dir=destination.parent) as temporary:
            staging = Path(temporary) / 'candidate'
            staging.mkdir()
            control_baseline = None

            def prepare_controls(root):
                nonlocal control_baseline
                if partial:
                    eiem_native_export.export_update.merge(
                        root, destination, original, author_format3, eiem_native_export, preserve_controls=True)
                else:
                    control_baseline = eiem_native_export.merge_export_controls(root, destination, scene, header)

            candidate = write_effect_directory(
                staging, mod_id, effects, author_format3,
                read_native_build, eiem_format, animation_library, shortcut_actions, switches,
                prepare_controls,
                existing_paths=eiem_native_export.export_update.published_layout(destination, header, identities) if partial else None,
                published_ids=identities, reserved_ids=header.sections() if partial else (),
                existing_effects=eiem_native_export.export_update.effect_layout(destination, header, eiem_format) if partial else None)

            def reader(path):
                return author_format3.read_format3_directory(path, animation_library)

            if partial and (destination / 'mod.ini').read_text(encoding='utf-8-sig') != original:
                raise ValueError('导出期间目标 mod.ini 已修改。请重新检查后再更新。')
            eiem_native_export.publish(staging, destination, reader, previous=previous,
                                       candidate=candidate, changes=changes)
            eiem_native_export.remember_export_resource_ids(scene, destination, mod_id, history, identities, candidate)
            if scene is not None and not partial:
                scene['eiem_export_control_baseline'] = control_baseline
    return False
