"""Blender author export through the shared nativepack writer.

Exports publish the single supported self-describing Format 3 directory.
"""
import configparser
import base64
import ctypes
from functools import lru_cache
import hashlib
import io
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import struct
import tempfile
import time
import types
import contextlib
try:
    from . import eiem_shared_resources as shared_resources
    from . import eiem_texture_compression as texture_compression
    from . import eiem_format as format_io
    from . import eiem_export_update as export_update
    from .nativepack.hashing import sha256_bytes
except ImportError:
    import eiem_shared_resources as shared_resources
    import eiem_texture_compression as texture_compression
    import eiem_format as format_io
    import eiem_export_update as export_update
    from nativepack.hashing import sha256_bytes


# Native partial exports used to rebuild the Blender snapshot on every click,
# even when the selected Mesh had not changed. Keep a bounded session cache;
# the add-on's content token includes vertices, weights, shapes, slots and ID
# revisions, so an edit naturally misses without trusting mtimes.
_NATIVE_SNAPSHOT_CACHE = {}
_NATIVE_SNAPSHOT_CACHE_LIMIT = 128
_NATIVE_MATERIAL_FIELDS_CACHE = {}
_TEXTURE_PAYLOAD_CACHE = {}
_TEXTURE_PAYLOAD_CACHE_BYTES = 192 * 1024 * 1024
_NATIVE_TEXTURE_COMPRESSION_CACHE_BYTES = 512 * 1024 * 1024
_NATIVE_TEXTURE_COMPRESSION_CACHE_MAGIC = b'EIEMBCN1'
_NATIVE_TEXTURE_COMPRESSION_CODE_HASH = None
_NATIVE_TEXTURE_COMPRESSOR_HASHES = {}
_FORMAT3_WRITER_LIBRARIES = {}
_PUBLISHED_MESH_INPUTS = {}
_PHYSICS_PAYLOAD_CACHE = {}
_CONTROL_SECTION = re.compile(r'^\[([A-Za-z0-9_.-]+)\][ \t]*\r?$', re.M)
_CONTROL_PREFIXES = ('Parameter', 'Action', 'Event', 'Binding', 'UI', 'Rule', 'Transition',
                     'ClothProfile', 'Dissolve', 'CharacterSurface', 'Key', 'Bone', 'Timeline',
                     'Audio', 'RigProfile', 'Variant', 'Stage', 'ActorSlot', 'ActorPrefab', 'Contact')
LATEST_INI_SCRIPT_VERSION = 2


def _is_logical_resource_path(path):
    return (isinstance(path, str) and '\0' not in path and '\\' not in path and
            ':' not in path and path.lower().startswith(('assets/', 'packages/')) and
            all(part not in ('', '.', '..') for part in path.split('/')))


class _TypedAuthorWriter:
    def __init__(self):
        self.data = bytearray()

    def integer(self, value):
        self.data.extend(int(value).to_bytes(8, 'little', signed=False))

    def signed_integer(self, value):
        self.data.extend(int(value).to_bytes(8, 'little', signed=True))

    def number(self, value):
        self.data.extend(struct.pack('<d', float(value)))

    def string(self, value):
        encoded = str(value).encode('utf-8', 'strict')
        self.integer(len(encoded))
        self.data.extend(encoded)

    def blob(self, value):
        value = bytes(value)
        self.integer(len(value))
        self.data.extend(value)

    def strings(self, values):
        values = list(values)
        self.integer(len(values))
        for value in values:
            self.string(value)


def _typed_author_input(mod_id, templates, meshes, textures):
    writer = _TypedAuthorWriter()
    writer.string('EFF_AUTHOR_TYPED_INPUT/1')
    writer.string(mod_id)
    template_indices = {}
    writer.integer(len(templates))
    for index, row in enumerate(templates):
        key = (row['kind'], row['path'], row['asset'])
        template_indices[key] = index
        for value in (row['kind'], row['path'], row['asset'], row['cab']):
            writer.string(value)
        writer.signed_integer(row['pathId'])
        writer.string(row['file'])
        writer.string(row['sha256'])
    writer.integer(len(meshes))
    for row in meshes:
        for value in (row['partId'], row['meshId'], row['path'], row['material'],
                      row['targetPath'], row['targetAsset']):
            writer.string(value)
        index = template_indices.get(('Mesh', row['targetPath'], row['targetAsset']))
        if index is None:
            raise ValueError('Format 3 Mesh template is not declared: ' + row['targetPath'] + ' / ' + row['targetAsset'])
        writer.integer(index)
        writer.integer(row['vertices'])
        writer.integer(row['indices'])
        writer.strings(row['bonePaths'])
        writer.strings(row['shapeNames'])
        fields = row['fieldData']
        writer.integer(len(fields))
        for name in sorted(fields):
            writer.string(name)
            writer.blob(fields[name])
        writer.blob(row['authorData'])
    texture_templates = [index for index, row in enumerate(templates)
                         if row['kind'] == 'Texture2D']
    writer.integer(len(textures))
    for row in textures:
        writer.string(row['id'])
        writer.string(row['path'])
        if not texture_templates:
            raise ValueError('Format 3 Texture2D template is absent')
        writer.integer(texture_templates[0])
    return bytes(writer.data)


def published_native_meshes(meshes, manifest):
    """Resolve typed geometry through the INI's published Mesh declarations."""
    by_path={}
    for section in manifest.sections():
        if not section.startswith('Part'):continue
        declaration=manifest[section];mesh_id=declaration.get('mesh','')
        if mesh_id not in manifest:continue
        by_path.setdefault(manifest[mesh_id].get('path',''),[]).append((section,mesh_id,declaration))
    result=[]
    for row in meshes:
        candidates=by_path.get(row['path'],[])
        section = row['partId']
        exact = [candidate for candidate in candidates if candidate[0] == section]
        if not exact and len(candidates) == 1:
            exact = candidates
        if len(exact) != 1:
            raise ValueError('Format 3 typed geometry has no unique published Mesh Part: '+row['path'])
        section,mesh_id,declaration=exact[0]
        result.append(dict(row,partId=section,meshId=mesh_id,material=declaration.get('material','')))
    return result


def write_format3_native_assets(library_path, mod_id, templates, meshes,
                                textures, output_path, *, reuse=None):
    output_path = Path(output_path).resolve()
    if not output_path.is_dir() or not (output_path / 'mod.ini').is_file():
        raise ValueError('Format 3 typed writer requires a prepared candidate directory')
    manifest = configparser.ConfigParser(interpolation=None, delimiters=('=',), strict=True)
    manifest.optionxform = str
    with (output_path / 'mod.ini').open(encoding='utf-8-sig') as stream:
        manifest.read_file(stream)
    if (manifest.get('Mod', 'format', fallback='') != '3' or
            manifest.get('Mod', 'id', fallback='') != mod_id):
        raise ValueError('Format 3 typed writer candidate identity differs')
    # INI owns public names; the typed geometry request can still carry an
    # imported material's private author identity as provenance.
    meshes = published_native_meshes(meshes, manifest)
    if reuse is not None:
        meshes = [row for row in meshes if not reuse(row)]
        if not meshes and not textures:
            return '复用已发布网格'
    path = str(Path(library_path).resolve())
    modules, _ = pack_modules()
    from importlib import import_module
    import_module(modules['author_format3'].__package__ + '.control_program').configure(path)
    library = _FORMAT3_WRITER_LIBRARIES.get(path)
    if library is None:
        library = ctypes.CDLL(path)
        library.EFF_AuthorAssetsAbi.argtypes = []
        library.EFF_AuthorAssetsAbi.restype = ctypes.c_uint
        library.EFF_AuthorAssets_ExportTypedW.argtypes = [
            ctypes.POINTER(ctypes.c_ubyte), ctypes.c_size_t,
            ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_size_t]
        library.EFF_AuthorAssets_ExportTypedW.restype = ctypes.c_int
        _FORMAT3_WRITER_LIBRARIES[path] = library
    if library.EFF_AuthorAssetsAbi() != 3:
        raise ValueError('Format 3 typed author writer ABI is unsupported')
    input_bytes = _typed_author_input(mod_id, templates, meshes, textures)
    input_buffer = ctypes.c_char_p(input_bytes)
    response = ctypes.create_string_buffer(65536)
    status = library.EFF_AuthorAssets_ExportTypedW(
        ctypes.cast(input_buffer, ctypes.POINTER(ctypes.c_ubyte)), len(input_bytes),
        str(output_path), response, len(response))
    message = response.value.decode('utf-8', 'replace')
    if status and 'snapshot signature/version' in message and any(
            len(row.get('authorData', b'')) >= 12 and row['authorData'][:12] == b'EFFMESH\x00\x07\x00\x00\x00'
            for row in meshes):
        legacy_meshes = [
            dict(row, authorData=format_io._unwrap_mesh_snapshot(row['authorData']))
            if len(row.get('authorData', b'')) >= 12 and row['authorData'][:12] == b'EFFMESH\x00\x07\x00\x00\x00'
            else row
            for row in meshes
        ]
        input_bytes = _typed_author_input(mod_id, templates, legacy_meshes, textures)
        input_buffer = ctypes.c_char_p(input_bytes)
        response = ctypes.create_string_buffer(65536)
        status = library.EFF_AuthorAssets_ExportTypedW(
            ctypes.cast(input_buffer, ctypes.POINTER(ctypes.c_ubyte)), len(input_bytes),
            str(output_path), response, len(response))
        message = response.value.decode('utf-8', 'replace')
    if status:
        raise ValueError(message or 'Format 3 native author DLL failed')
    return message


def format3_native_records(format3, source, parts, textures, rules, *, mesh_paths=None):
    targets_by_part = {}
    for rule in rules:
        if rule['hidden']:
            continue
        for part_id in rule['parts']:
            targets_by_part.setdefault(part_id, set()).update(
                (target['sourcePath'], target['sourceAsset'])
                for target in rule['targets'])

    meshes = []
    if mesh_paths is None:
        mesh_paths = format3.named_resource_paths(
            [(part['partId'], part.get('object', part['partId'])) for part in parts],
            'meshes', '.effres')
    for part in parts:
        if part.get('animationOnly'):
            continue
        part_id = part['partId']
        targets = sorted(targets_by_part.get(part_id, ()))
        if not targets:
            raise ValueError('Format 3 Mesh Part has no declared target: ' + part_id)
        typed_targets = []
        for path, asset in targets:
            template = source.resolve('Mesh', path, asset)
            typed_targets.append((path, asset, template['native']['typeHash']))
        expected_type = part['nativeTypeHash']
        if any(type_hash != expected_type for _, _, type_hash in typed_targets):
            raise ValueError('Format 3 Mesh Part is shared by incompatible native templates: ' + part_id)
        target_path, target_asset, _ = typed_targets[0]
        section = format3.part_resource_id(part_id)
        meshes.append(dict(
            authoredPart=part_id,
            partId=section,
            meshId=format3.identifier('Mesh_' + section),
            path=mesh_paths[part_id],
            material=(format3.identifier(part['material']) if part.get('material') else ''),
            object=part.get('object', part_id),
            targetPath=target_path,
            targetAsset=target_asset,
            targets=tuple(targets),
            vertices=part['vertices'],
            indices=part['indices'],
            bonePaths=part['bonePaths'],
            shapeNames=part['shapeNames'],
            fieldData=part['fieldData'],
            authorData=part['authorData']))

    # DDS and its sampler/template declaration are authored by the INI writer.
    # No per-image native Texture scaffold is exported.
    return meshes, []


def mesh_content_groups(parts, records, previous, part_aliases):
    """Group exact authored geometry for the same native targets and Skeleton."""
    by_part = {part['partId']: part for part in parts if not part.get('animationOnly')}
    groups = {}
    for row in records:
        part = by_part[row['authoredPart']]
        section = part_aliases.get(row['partId'], row['partId'])
        old_mesh = previous.get(section, 'mesh', fallback='') if previous is not None else ''
        if previous is not None and not old_mesh:
            raise ValueError(f'[{section}] 找不到已发布的网格。请选齐资源后使用「导出所选 Mod」。')
        snapshot = format_io.mesh_snapshot_geometry(row['authorData'])
        key = (row['targets'], part.get('skeleton', ''), snapshot,
               tuple(sorted(row['fieldData'].items())))
        groups.setdefault(old_mesh, {}).setdefault(key, []).append(row)
    return groups


def plan_mesh_resources(parts, records, previous, destination, published_ids):
    part_aliases = {key: value for key, value in published_ids.items() if key.startswith('Part')}
    for key, value in published_ids.items():
        if key.startswith('Mesh_Part') and value.startswith('Mesh_Part'):
            old_part = value.removeprefix('Mesh_')
            if previous is not None and old_part in previous:
                part_aliases.setdefault(key.removeprefix('Mesh_'), old_part)
    if previous is not None:
        # Import can rebuild a material switch with a new Blender control ID.
        # The published Part still belongs to the same slot and option index.
        options = re.compile(r'(Part.+_switch_)(?:[0-9a-f]{16}_)?([0-9]+)')
        published_options = {}
        for section in previous.sections():
            if (match := options.fullmatch(section)) and previous[section].get('mesh'):
                published_options.setdefault(match.groups(), []).append(section)
        for row in records:
            section = row['partId']
            if section in previous or section in part_aliases:
                continue
            if (match := options.fullmatch(section)):
                candidates = published_options.get(match.groups(), ())
                if len(candidates) == 1:
                    part_aliases[section] = candidates[0]
    groups = mesh_content_groups(parts, records, previous, part_aliases)
    mesh_ids = {}
    writer_rows = []
    reused = {}
    if previous is None:
        for rows in groups.get('', {}).values():
            representative = min(rows, key=lambda row: row['partId'])
            mesh_id = representative['meshId']
            mesh_ids.update((row['authoredPart'], mesh_id) for row in rows)
            writer_rows.append((mesh_id, representative))
        return mesh_ids, writer_rows, reused, part_aliases

    old_users = export_update.mesh_uses(previous)
    occupied = {section.casefold() for section in previous.sections()}
    externally_used = {value for section in previous.sections() for name, value in previous[section].items()
                       if name.startswith('author.') and name.endswith('.resource')}
    for old_mesh, variants_by_content in sorted(groups.items()):
        variants = sorted(variants_by_content.items(), key=lambda item: min(row['partId'] for row in item[1]))
        if len(old_users[old_mesh]) == 1 and old_mesh not in externally_used:
            rows, = variants_by_content.values()
            row, = rows
            mesh_ids[row['authoredPart']] = old_mesh
            writer_rows.append((old_mesh, row))
            continue
        old_path = export_update._resource_file(destination, previous[old_mesh]['path'])
        if not old_path.is_file():
            raise ValueError(f'[{old_mesh}] 缺少已发布的网格。请选齐资源后使用「导出所选 Mod」。')
        old_snapshot = format_io.mesh_snapshot_geometry(
            format_io.read_format3_mesh_resource(old_path, snapshot_only=True))
        selected = {part_aliases.get(row['partId'], row['partId'])
                    for _, rows in variants for row in rows}
        pinned = bool(old_users[old_mesh] - selected) or old_mesh in externally_used
        matching = [key for key, _ in variants if key[2] == old_snapshot and
                    key[1] == previous[old_mesh].get('skeleton', '')]
        unchanged = matching[0] if len(matching) == 1 else None
        primary = unchanged if unchanged is not None or pinned else variants[0][0]
        for key, rows in variants:
            representative = min(rows, key=lambda row: row['partId'])
            if key == primary:
                mesh_id = old_mesh
                if key == unchanged:
                    reused[mesh_id] = old_path
                else:
                    writer_rows.append((mesh_id, representative))
            else:
                stem = 'Mesh_' + part_aliases.get(representative['partId'], representative['partId'])
                mesh_id, suffix = stem, 2
                while mesh_id.casefold() in occupied:
                    mesh_id = f'{stem}_{suffix}'
                    suffix += 1
                occupied.add(mesh_id.casefold())
                writer_rows.append((mesh_id, representative))
            mesh_ids.update((row['authoredPart'], mesh_id) for row in rows)
    return mesh_ids, writer_rows, reused, part_aliases


class _MeshSnapshot(dict):
    """Keep native encodings with the exact snapshot that produced them."""
    def __init__(self, values):
        super().__init__(values)
        self.native_fields = {}
        self.parts = None
        self.used_bones = None


def _snapshot_parts(snapshot, encode):
    if isinstance(snapshot, _MeshSnapshot) and snapshot.parts is not None:
        return snapshot.parts
    parts = [(slot, part, encode(part)) for slot, part in split_material(snapshot)]
    if isinstance(snapshot, _MeshSnapshot):
        snapshot.parts = parts
    return parts


def _snapshot_used_bones(snapshot):
    if isinstance(snapshot, _MeshSnapshot) and snapshot.used_bones is not None:
        return snapshot.used_bones
    slots = {slot for weights, indices in snapshot['skin']
             for weight, slot in zip(weights, indices) if weight > 0}
    used = {snapshot['bone_paths'][slot] for slot in slots}
    if isinstance(snapshot, _MeshSnapshot):
        snapshot.used_bones = used
    return used


def _physics_payload(source, physics, evidence, document, skeleton, targets):
    """Reuse native bytes only while the authored graph and source templates match."""
    templates = []
    for kind, identity in sorted(physics.native_templates(evidence).items()):
        cab, _ = identity.rsplit(':', 1)
        source.verify_snapshot(cab)
        templates.append((kind, identity, source.rows[cab]['snapshot']['sha256']))
    signature = (document, tuple(templates),
                 tuple((key, tuple(rows)) for key, rows in sorted(targets.items())),
                 tuple((record, is_source) for _, record, is_source in skeleton))
    key = source.package, document['id']
    cached = _PHYSICS_PAYLOAD_CACHE.pop(key, None)
    if cached is not None and cached[0] == signature:
        data = cached[1]
    else:
        data = physics.build_resource(source, evidence, document, skeleton, targets)
    _PHYSICS_PAYLOAD_CACHE[key] = signature, data
    while len(_PHYSICS_PAYLOAD_CACHE) > 8:
        _PHYSICS_PAYLOAD_CACHE.pop(next(iter(_PHYSICS_PAYLOAD_CACHE)))
    return data


def _cached_mesh_snapshot(addon, obj, skin_cache=None):
    options = dict(return_snapshot=True)
    if skin_cache is not None:
        options['skin_cache'] = skin_cache
    token_fn = getattr(addon, '_mesh_resource_token', None)
    if token_fn is None:
        return addon.write_mesh(None, obj, **options), False
    token = token_fn(obj)
    if token is None:
        pointer = int(obj.as_pointer())
        for previous in tuple(_NATIVE_SNAPSHOT_CACHE):
            if previous[0] == pointer:
                del _NATIVE_SNAPSHOT_CACHE[previous]
        return addon.write_mesh(None, obj, **options), False
    key = (int(obj.as_pointer()), token)
    cached = _NATIVE_SNAPSHOT_CACHE.get(key)
    if cached is not None:
        return cached, True
    snapshot = _MeshSnapshot(addon.write_mesh(None, obj, **options))
    # Keep the current version of each object, rather than letting old edits
    # evict still-useful snapshots of all its unchanged siblings.
    for previous in list(_NATIVE_SNAPSHOT_CACHE):
        if previous[0] == key[0]:
            del _NATIVE_SNAPSHOT_CACHE[previous]
    _NATIVE_SNAPSHOT_CACHE[key] = snapshot
    while len(_NATIVE_SNAPSHOT_CACHE) > _NATIVE_SNAPSHOT_CACHE_LIMIT:
        _NATIVE_SNAPSHOT_CACHE.pop(next(iter(_NATIVE_SNAPSHOT_CACHE)))
    return snapshot, False


def native_mesh_fields(modules, source, target, author, snapshot, slot, name, encode):
    # Validate current source bytes even on a hit; a matching manifest string
    # must not hide a missing/corrupt source snapshot.
    verify_snapshot = getattr(source, 'verify_snapshot', None)
    if verify_snapshot is None:
        source.file(target)
    else:
        verify_snapshot(target['native']['cab'])
    source_hash = source.rows[target['native']['cab']]['snapshot']['sha256']
    key = (target['identity'], source_hash, target['native']['typeHash'], slot, name,
           modules['mesh'].native_mesh, encode)
    cache = getattr(snapshot, 'native_fields', None)
    if cache is not None and key in cache:
        return cache[key]
    mesh, _ = modules['mesh'].native_mesh(source.tree(target), author, name)
    fields = {field: encode(mesh[field]) for field in modules['delta_apply'].GEOMETRY_FIELDS}
    if cache is not None:
        cache[key] = fields
    return fields

def _nativepack_name():
    local = Path(__file__).parent / 'nativepack'
    canonical = Path(__file__).resolve().parents[1] / 'nativepack'
    root = canonical if (canonical / 'author_source.py').is_file() else local
    if not (root/'author_source.py').is_file():
        raise ValueError('缺少 EFF 原生导出模块，请安装完整插件包')
    # Blender loads this file as part of the add-on package, while small
    # diagnostics import it directly with ``spec_from_file_location``.
    # Keep both entry paths on the same canonical package object.
    name = (__package__ or '_eiem_blender_export') + '.nativepack'
    loaded = sys.modules.get(name)
    loaded_root = Path(next(iter(getattr(loaded, '__path__', (''))), '')).resolve() if loaded else None
    if loaded is not None and loaded_root != root.resolve():
        # A Blender reload can retain a previous package object. Remove that
        # package and its children before importing from the canonical root.
        for key in list(sys.modules):
            if key == name or key.startswith(name + '.'):
                del sys.modules[key]
        loaded = None
    if loaded is None:
        spec = importlib.util.spec_from_file_location(name, root/'__init__.py',
                                                      submodule_search_locations=[str(root)])
        # The canonical core is a namespace package, with no initializer.
        if not (root/'__init__.py').exists():
            module = types.ModuleType(name); module.__path__ = [str(root)]
        else:
            module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        sys.modules[name] = module
    return name


def input_keys():
    from importlib import import_module
    return import_module(_nativepack_name() + '.input_keys')


def pack_modules():
    from importlib import import_module
    name = _nativepack_name()
    modules = {n: import_module(name+'.'+n) for n in
               ('author_source', 'mesh', 'delta_apply', 'type_tree', 'author_format3', 'effect_native', 'state_rules')}
    dll = shared_resources.native_tool_file('eff_author_core.dll')
    return modules, dll

def token(value):
    return re.sub(r'[^A-Za-z0-9_.-]', '_', str(value))


def imported_part_owners(objects, collections):
    """Blender copies Object properties, so keep the owner reference on the import collection."""
    import_ids = {obj.get('eiem_import_id') for obj in objects} - {None, ''}
    return {(collection['eiem_import_id'], row['part']): row['object']
            for collection in collections
            if collection.get('eiem_import_id') in import_ids
            for row in collection.get('eiem_part_owners', ())}


def imported_part_id(obj, owners):
    part = obj.get('eiem_part_section', '')
    key = (obj.get('eiem_import_id', ''), part)
    return part if owners.get(key, obj) in (obj, None) else ''


def mesh_part_id(name, slot, split_count, imported_section='', previous_parts=()):
    # INI bindings address Part IDs, not Blender object names. Preserve the
    # imported Part even after rename; newly added slots get separate IDs.
    if imported_section:
        section = str(imported_section)
        if not section.startswith('Part') or token(section) != section:
            raise ValueError('导入的 Part 标识无效：' + section)
        identity = 'Mesh' + section[4:]
        return identity if split_count == 1 or slot == 0 else identity + '_mat' + str(slot)
    original = str(name)
    normalized = token(original)
    # Sanitizing Chinese/spaced names can merge distinct objects. Keep the
    # suffix tied to the original name so partial exports use the same ID.
    digest = hashlib.sha256(original.encode('utf-8')).hexdigest()
    if normalized != original:
        normalized += '_' + digest[:16]
    identifier = 'Mesh' + normalized.removeprefix('Mesh')
    suffix = '_mat' + str(slot)
    legacy = identifier if split_count == 1 else identifier + suffix
    for candidate in dict.fromkeys((legacy, identifier + suffix, identifier)):
        if candidate == identifier and split_count > 1 and slot != 0:
            continue
        if 'Part' + candidate[4:] in previous_parts:
            return candidate
    if len(identifier) <= 28:
        return legacy
    # Keep the part make-up and numbered duplicate readable. The hash uses
    # the complete object name so exporting a subset never renumbers parts.
    stem = token(original).removeprefix('Mesh')
    match = re.fullmatch(r'S_actor_.+?_(?P<part>[A-Za-z]+_\d+)_lod\d+_?(?P<index>.*)', stem)
    if match:
        stem = '_'.join(filter(None, (match['part'], match['index'])))
    stem = stem[:14].strip('._-') or 'Section'
    compact = 'Mesh' + stem + '_' + digest[:10]
    if slot == 0 and 'Part' + (compact + suffix)[4:] in previous_parts:
        return compact + suffix
    return compact if slot == 0 else compact + suffix


def control_program_source(preserved):
    """Keep imported declarations internally; author widgets supply edits."""
    source = (preserved or {}).get('program_source') or ''
    return '\n'.join(source.values()) if isinstance(source, dict) else source


def _ini_sections(text):
    headers = list(_CONTROL_SECTION.finditer(text))
    return {header[1]: text[header.start():headers[index + 1].start() if index + 1 < len(headers) else len(text)]
            for index, header in enumerate(headers)}


def read_export_ini(text):
    ini = configparser.ConfigParser(interpolation=None, delimiters=('=',), strict=True)
    ini.optionxform = str
    ini.read_string(text)
    return ini


def _path_key(path):
    text = str(path)
    return text.casefold() if os.name == 'nt' else text


def _history_lookup(history, destination):
    key = str(destination)
    if key in history:
        return history[key]
    if os.name == 'nt':
        folded = key.casefold()
        for existing_key, value in history.items():
            if existing_key.casefold() == folded:
                return value
    return None


def _renamed_history_entry(history, destination, scene, previous, resource_history=None):
    """Find a saved per-destination entry when a published Mod folder was renamed or copied."""
    if previous is None or not history:
        return None
    prev_mod = previous.get('Mod', 'id', fallback='').strip()
    if not prev_mod:
        return None
    if resource_history is None:
        resource_history = json.loads(scene.get('eiem_export_resource_ids', '{}')) if scene is not None else {}

    def recorded_mod(path_text):
        saved_res = _history_lookup(resource_history, path_text)
        return saved_res.get('mod') if isinstance(saved_res, dict) else None

    def matches_mod(path_text):
        recorded = recorded_mod(path_text)
        if recorded:
            return recorded == prev_mod
        return token(Path(path_text).name) == prev_mod

    last_dir = str(getattr(scene, 'eiem_export_last_directory', '') or '').strip() if scene is not None else ''
    if last_dir:
        entry = _history_lookup(history, last_dir)
        if entry is not None and (
                recorded_mod(last_dir) == prev_mod or
                (matches_mod(last_dir) and not (Path(last_dir) / 'mod.ini').is_file())):
            return entry

    parent_key = _path_key(Path(destination).resolve().parent)
    matches = []
    for path_text, entry in history.items():
        candidate = Path(path_text)
        if _path_key(candidate.parent) != parent_key:
            continue
        if matches_mod(path_text) and not (candidate / 'mod.ini').is_file():
            matches.append(entry)
    if len(matches) == 1:
        return matches[0]
    return None


def export_resource_ids(scene, destination, previous):
    history = json.loads(scene.get('eiem_export_resource_ids', '{}')) if scene is not None else {}
    saved = _history_lookup(history, destination)
    if saved is None:
        saved = _renamed_history_entry(history, destination, scene, previous, resource_history=history)
    saved = saved or {}
    if previous is None or saved.get('mod') != previous['Mod']['id']:
        return history, {}
    return history, {key: value for key, value in saved['ids'].items() if value in previous}


def remember_export_resource_ids(scene, destination, mod_id, history, identities, written):
    if scene is None:
        return
    locations = written['_resourceLocations']
    identities.update((key, row['id']) for key, row in locations.items() if key != row['id'])
    identities.update((key, value) for key, value in written.get('_partIds', {}).items() if key != value)
    history[str(destination)] = dict(mod=mod_id, ids=identities)
    scene['eiem_export_resource_ids'] = json.dumps(history, ensure_ascii=False, separators=(',', ':'))


def is_control_section(name):
    return name.startswith(_CONTROL_PREFIXES) and not name.startswith('Keyframe')


def _normalized_ini_section(name, raw):
    if raw is None:
        return None
    try:
        ini = read_export_ini(raw)
    except configparser.Error:
        return None
    if name not in ini:
        return None
    return {
        key: '\n'.join(line.strip() for line in value.splitlines()).strip('\n')
        for key, value in ini[name].items()
    }


_INI_VARIABLE_RE = re.compile(r'\$[A-Za-z_][A-Za-z0-9_]*')
_WIDGET_CONTROL_PREFIXES = ('Parameter', 'Key')


def _disk_control_baseline_path(destination):
    key = _path_key(Path(destination).resolve())
    digest = hashlib.sha256(key.encode('utf-8')).hexdigest()[:24]
    return (shared_resources.metadata_root() / 'export-control-baselines' / (digest + '.json')).resolve()


def _read_disk_control_baseline(destination):
    path = _disk_control_baseline_path(destination)
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return None, 0.0
    if not isinstance(payload, dict) or not isinstance(payload.get('sections'), dict):
        return None, 0.0
    return payload['sections'], float(payload.get('saved_at', 0.0) or 0.0)


def _write_disk_control_baseline(destination, sections):
    if not isinstance(sections, dict):
        return
    path = _disk_control_baseline_path(destination)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(destination=str(Path(destination).resolve()), saved_at=time.time(), sections=sections)
        path.write_text(json.dumps(payload, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    except OSError:
        pass


def _is_widget_control_section(name):
    return name.startswith(_WIDGET_CONTROL_PREFIXES) and not name.startswith('Keyframe')


def _rehead_ini_section(raw, new_name):
    return re.sub(r'^\[[^\]]+\]', f'[{new_name}]', raw, count=1)


def _parameter_variable(name, raw):
    if not name.startswith('Parameter') or not raw:
        return ''
    norm = _normalized_ini_section(name, raw)
    if not norm:
        return ''
    variable = norm.get('variable', '').strip()
    return variable if _INI_VARIABLE_RE.fullmatch(variable) else ''


def _key_semantic_id(name, raw):
    if not name.startswith('Key') or name.startswith('Keyframe') or not raw:
        return None
    norm = _normalized_ini_section(name, raw)
    if not norm:
        return None
    variables = [key for key in norm if key.startswith('$') and _INI_VARIABLE_RE.fullmatch(key)]
    if len(variables) != 1:
        return None
    variable = variables[0]
    kind = norm.get('type', '').strip().lower()
    if kind in ('cycle', 'press'):
        return (variable, kind, '')
    if kind == 'hold':
        lowered = name.lower()
        if 'increase' in lowered:
            direction = 'increase'
        elif 'decrease' in lowered or 'rease' in lowered:
            direction = 'decrease'
        else:
            direction = norm.get(variable, '').strip()
        return (variable, kind, direction)
    return None


def _rewrite_ini_variables(raw, rename_map):
    if not rename_map or not raw:
        return raw
    lines = []
    for line in raw.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith(('#', ';', '[')):
            lines.append(line)
        else:
            lines.append(_INI_VARIABLE_RE.sub(lambda m: rename_map.get(m[0], m[0]), line))
    return ''.join(lines)


def _section_referenced_variables(sections):
    required = set()
    anim_speeds = {}
    anim_sampled = set()
    effect_vars = set()
    for name, raw in sections.items():
        if is_control_section(name) or name in ('Mod', 'Constants'):
            continue
        norm = _normalized_ini_section(name, raw)
        if not norm:
            continue
        if name.startswith('Part'):
            if 'visible' in norm:
                required.update(_INI_VARIABLE_RE.findall(norm['visible']))
            for key, value in norm.items():
                if key.startswith(('shape.', 'source_shape.')) and _INI_VARIABLE_RE.fullmatch(value.strip()):
                    required.add(value.strip())
        elif name.startswith(('AttachEffect', 'ReplaceEffect')):
            variable = norm.get('variable', '').strip()
            if _INI_VARIABLE_RE.fullmatch(variable):
                required.add(variable)
                effect_vars.add(variable)
        elif name.startswith('Animation'):
            speed_var = norm.get('speed_variable', '').strip()
            if _INI_VARIABLE_RE.fullmatch(speed_var):
                required.add(speed_var)
                anim_speeds[speed_var] = norm.get('speed', '1').strip()
            for key, value in norm.items():
                if key.startswith('track.') and _INI_VARIABLE_RE.fullmatch(value.strip()):
                    required.add(value.strip())
                    anim_sampled.add(value.strip())
        elif name.startswith('MaterialTrack'):
            variable = norm.get('variable', '').strip()
            if _INI_VARIABLE_RE.fullmatch(variable):
                required.add(variable)
    return required, anim_speeds, anim_sampled, effect_vars


def _declared_ini_variables(sections):
    declared = set()
    for name, raw in sections.items():
        if name == 'Constants':
            norm = _normalized_ini_section(name, raw) or {}
            for key in norm:
                var = key[8:] if key.startswith('persist ') else key
                if _INI_VARIABLE_RE.fullmatch(var):
                    declared.add(var)
        elif name.startswith('Parameter'):
            var = _parameter_variable(name, raw)
            if var:
                declared.add(var)
    return declared


def _detect_variable_renames(sections, existing, baseline, previous):
    gen_param_vars = {name: var for name, raw in sections.items() if (var := _parameter_variable(name, raw))}
    disk_param_vars = {name: var for name, raw in existing.items() if (var := _parameter_variable(name, raw))}
    base_param_vars = {name: var for name, raw in baseline.items() if (var := _parameter_variable(name, raw))}
    disk_declared = _declared_ini_variables(existing)
    gen_declared = _declared_ini_variables(sections)
    renames = {}

    for name, old_var in gen_param_vars.items():
        new_var = disk_param_vars.get(name, '')
        if not new_var or new_var == old_var:
            continue
        if name in base_param_vars and base_param_vars[name] != old_var:
            continue
        if old_var in disk_declared or new_var in gen_declared or new_var in renames.values():
            continue
        renames[old_var] = new_var

    # Also detect renames when the user renamed both the [Parameter...] section header and its variable,
    # or renamed an Animation speed_variable / MaterialTrack variable.
    remaining = {var for var in gen_declared if var not in renames and var not in disk_declared}
    if remaining and previous is not None:
        inferred = {}
        for name, raw in sections.items():
            if name not in previous:
                continue
            norm = _normalized_ini_section(name, raw)
            if not norm:
                continue
            prev_row = previous[name]
            if name.startswith('Part'):
                vis_gen = norm.get('visible', '').strip()
                vis_prev = prev_row.get('visible', '').strip()
                if vis_gen and vis_prev:
                    gen_vars = list(dict.fromkeys(_INI_VARIABLE_RE.findall(vis_gen)))
                    prev_vars = list(dict.fromkeys(_INI_VARIABLE_RE.findall(vis_prev)))
                    if len(gen_vars) == 1 and len(prev_vars) == 1 and gen_vars[0] in remaining:
                        if vis_gen.replace(gen_vars[0], prev_vars[0]) == vis_prev:
                            inferred.setdefault(gen_vars[0], set()).add(prev_vars[0])
                for key, old_var in norm.items():
                    if not key.startswith(('shape.', 'source_shape.')) or old_var not in remaining:
                        continue
                    new_var = prev_row.get(key, '').strip()
                    if _INI_VARIABLE_RE.fullmatch(new_var):
                        inferred.setdefault(old_var, set()).add(new_var)
            elif name.startswith(('AttachEffect', 'ReplaceEffect', 'MaterialTrack')):
                old_var = norm.get('variable', '').strip()
                if old_var in remaining:
                    new_var = prev_row.get('variable', '').strip()
                    if _INI_VARIABLE_RE.fullmatch(new_var):
                        inferred.setdefault(old_var, set()).add(new_var)
            elif name.startswith('Animation'):
                for key, old_var in norm.items():
                    if (key == 'speed_variable' or key.startswith('track.')) and old_var in remaining:
                        new_var = prev_row.get(key, '').strip()
                        if _INI_VARIABLE_RE.fullmatch(new_var):
                            inferred.setdefault(old_var, set()).add(new_var)
        for old_var, candidates in inferred.items():
            if len(candidates) != 1:
                continue
            new_var = next(iter(candidates))
            if new_var != old_var and new_var in disk_declared and new_var not in gen_declared and new_var not in renames.values():
                renames[old_var] = new_var
    return renames


def _merge_fields_raw(current, generated, norm_current, norm_generated, *, base=None, norm_base=None,
                      allow_widget_resolution=False, section_name=''):
    def fields(raw):
        starts = list(re.finditer(r'^([^#;\s\[=][^=\n]*?)[ \t]*=', raw, re.M))
        return {line[1].strip(): raw[line.start():starts[i + 1].start() if i + 1 < len(starts) else len(raw)]
                for i, line in enumerate(starts)}

    edited, authored = fields(current), fields(generated)
    baseline = fields(base) if base is not None else {}
    prefix = current[:len(current) - sum(map(len, edited.values()))]
    if prefix and not prefix.endswith('\n'):
        prefix += '\n'
    output = [prefix]
    for field in dict.fromkeys([*edited, *authored]):
        old, disk, blend = baseline.get(field), edited.get(field), authored.get(field)
        old_val = norm_base.get(field) if norm_base is not None else None
        disk_val = norm_current.get(field) if norm_current is not None else None
        blend_val = norm_generated.get(field) if norm_generated is not None else None
        if disk == blend or (disk_val is not None and disk_val == blend_val):
            chosen = disk if disk is not None else blend
        elif base is None:
            # No baseline: for widget-owned Parameter/Key sections, preserve disk overrides
            # while filling in any missing required fields from Blender's generated output.
            chosen = disk if disk is not None else blend
        elif disk == old or (disk_val is not None and disk_val == old_val):
            chosen = blend
        elif blend == old or (blend_val is not None and blend_val == old_val):
            chosen = disk
        elif allow_widget_resolution:
            # Both disk and Blender explicitly changed the same widget-owned field;
            # apply Blender's live export value rather than deadlocking the export.
            chosen = blend
        else:
            raise ValueError(f'INI 与 Blender 同时修改了 [{section_name}] 的 {field}')
        if chosen is not None:
            if not chosen.endswith('\n'):
                chosen += '\n'
            output.append(chosen)
    return ''.join(output)


def _merge_control_section(name, base, current, generated, *, allow_widget_resolution=False):
    if current == generated or current == base:
        return generated
    if generated == base:
        return current
    norm_base = _normalized_ini_section(name, base)
    norm_current = _normalized_ini_section(name, current)
    norm_generated = _normalized_ini_section(name, generated)
    if norm_current is not None and norm_generated is not None and norm_current == norm_generated:
        return current
    if norm_current is not None and norm_base is not None and norm_current == norm_base:
        return generated
    if norm_generated is not None and norm_base is not None and norm_generated == norm_base:
        return current
    if current is None or generated is None:
        if base is None:
            raise ValueError(f'INI 与 Blender 的控制声明冲突：[{name}]')
        if allow_widget_resolution:
            return generated
        raise ValueError(f'INI 与 Blender 的控制声明冲突：[{name}]')
    if base is None:
        if not allow_widget_resolution:
            raise ValueError(f'INI 与 Blender 的控制声明冲突：[{name}]')
        return _merge_fields_raw(current, generated, norm_current, norm_generated,
                                 allow_widget_resolution=True, section_name=name)
    return _merge_fields_raw(current, generated, norm_current, norm_generated,
                             base=base, norm_base=norm_base,
                             allow_widget_resolution=allow_widget_resolution, section_name=name)


def _set_ini_field(raw, field, value):
    pattern = r'(?m)^([ \t]*' + re.escape(field) + r'[ \t]*=[ \t]*)[^\r\n]*'
    updated, count = re.subn(pattern, lambda m: m[1] + str(value), raw, count=1)
    if count:
        return updated
    return raw.rstrip('\n') + f'\n{field}={value}\n'


def _reconcile_merged_parameters(sections, generated_rewritten, anim_sampled, anim_speeds, effect_vars):
    """Keep merged Parameter/Key ranges consistent when combining disk edits with Blender exports."""
    param_sections = {var: name for name, raw in sections.items() if (var := _parameter_variable(name, raw))}
    gen_param_sections = {var: name for name, raw in generated_rewritten.items() if (var := _parameter_variable(name, raw))}

    for var, speed in anim_speeds.items():
        sec = param_sections.get(var)
        if not sec:
            continue
        cur = _normalized_ini_section(sec, sections[sec])
        if not cur:
            continue
        raw = sections[sec]
        if cur.get('persist', '').lower() not in ('true', '1'):
            raw = _set_ini_field(raw, 'persist', 'true')
        try:
            if float(cur.get('default', '')) != float(speed):
                raw = _set_ini_field(raw, 'default', speed)
        except ValueError:
            raw = _set_ini_field(raw, 'default', speed)
        sections[sec] = raw

    for var in anim_sampled:
        sec = param_sections.get(var)
        gen_sec = gen_param_sections.get(var)
        if not sec or not gen_sec:
            continue
        cur = _normalized_ini_section(sec, sections[sec])
        gen = _normalized_ini_section(gen_sec, generated_rewritten[gen_sec])
        if not cur or not gen or 'min' not in cur or 'max' not in cur or 'min' not in gen or 'max' not in gen:
            continue
        try:
            cur_min, cur_max = float(cur['min']), float(cur['max'])
            gen_min, gen_max = float(gen['min']), float(gen['max'])
        except ValueError:
            continue
        raw = sections[sec]
        if cur_min > gen_min:
            raw = _set_ini_field(raw, 'min', gen['min'])
        if cur_max < gen_max:
            raw = _set_ini_field(raw, 'max', gen['max'])
        sections[sec] = raw

    for var in effect_vars:
        sec = param_sections.get(var)
        if not sec:
            continue
        cur = _normalized_ini_section(sec, sections[sec])
        if not cur:
            continue
        raw = sections[sec]
        if cur.get('min') != '0':
            raw = _set_ini_field(raw, 'min', '0')
        if cur.get('max') != '1':
            raw = _set_ini_field(raw, 'max', '1')
        try:
            if float(cur.get('default', '1')) not in (0.0, 1.0):
                raw = _set_ini_field(raw, 'default', '1')
        except ValueError:
            raw = _set_ini_field(raw, 'default', '1')
        sections[sec] = raw

    # Reconcile cycle Key bindings with their Parameter default/min/max when cross-source merge diverged.
    for name, raw in list(sections.items()):
        if not name.startswith('Key') or name.startswith('Keyframe'):
            continue
        norm = _normalized_ini_section(name, raw)
        if not norm or norm.get('type', '').strip().lower() != 'cycle':
            continue
        variables = [k for k in norm if k.startswith('$') and _INI_VARIABLE_RE.fullmatch(k)]
        if len(variables) != 1:
            continue
        var = variables[0]
        p_sec = param_sections.get(var)
        if not p_sec:
            continue
        p_norm = _normalized_ini_section(p_sec, sections[p_sec])
        if not p_norm or 'default' not in p_norm:
            continue
        try:
            values = [float(v.strip()) for v in norm[var].split(',') if v.strip()]
            default_val = float(p_norm['default'])
        except ValueError:
            continue
        if not values:
            continue
        p_raw = sections[p_sec]
        if 'min' in p_norm:
            try:
                if float(p_norm['min']) > min(values):
                    p_raw = _set_ini_field(p_raw, 'min', format(min(values), '.17g'))
            except ValueError:
                pass
        if 'max' in p_norm:
            try:
                if float(p_norm['max']) < max(values):
                    p_raw = _set_ini_field(p_raw, 'max', format(max(values), '.17g'))
            except ValueError:
                pass
        if default_val not in values:
            gen_sec = gen_param_sections.get(var)
            gen_norm = _normalized_ini_section(gen_sec, generated_rewritten[gen_sec]) if gen_sec else None
            fallback = None
            if gen_norm and 'default' in gen_norm:
                try:
                    cand = float(gen_norm['default'])
                    if cand in values:
                        fallback = gen_norm['default']
                except ValueError:
                    pass
            if fallback is None:
                fallback = format(values[0], '.17g')
            p_raw = _set_ini_field(p_raw, 'default', fallback)
        sections[p_sec] = p_raw

    # Keep every Parameter's default within [min, max] if bounds exist.
    for var, p_sec in param_sections.items():
        p_norm = _normalized_ini_section(p_sec, sections[p_sec])
        if not p_norm or 'default' not in p_norm or 'min' not in p_norm or 'max' not in p_norm:
            continue
        try:
            low, high, default_val = float(p_norm['min']), float(p_norm['max']), float(p_norm['default'])
        except ValueError:
            continue
        if low <= default_val <= high or low > high:
            continue
        clamped = min(max(default_val, low), high)
        sections[p_sec] = _set_ini_field(sections[p_sec], 'default', format(clamped, '.17g'))


def _merge_constants_section(sections, previous, var_renames, anim_speeds):
    param_vars = {var for name, raw in sections.items() if (var := _parameter_variable(name, raw))}
    cur_rows = {}
    if 'Constants' in sections:
        cur_ini = read_export_ini(sections['Constants'])
        if 'Constants' in cur_ini:
            for key, value in cur_ini['Constants'].items():
                var = key[8:] if key.startswith('persist ') else key
                if var in param_vars:
                    continue
                cur_rows[var] = (key, value)
    if previous is not None and 'Constants' in previous:
        for key, value in previous['Constants'].items():
            persist = key.startswith('persist ')
            raw_var = key[8:] if persist else key
            var = var_renames.get(raw_var, raw_var)
            if not _INI_VARIABLE_RE.fullmatch(var):
                continue
            if var in param_vars or var in anim_speeds or var in cur_rows:
                continue
            out_key = ('persist ' if persist else '') + var
            cur_rows[var] = (out_key, value)
    for var, speed in anim_speeds.items():
        if var not in param_vars:
            cur_rows[var] = ('persist ' + var, speed)
    if cur_rows:
        block = '[Constants]\n' + ''.join(f'{k}={v}\n' for k, v in cur_rows.values())
        if 'Constants' in sections:
            sections['Constants'] = block
        else:
            rebuilt = {}
            inserted = False
            for key, value in sections.items():
                rebuilt[key] = value
                if key == 'Mod' and not inserted:
                    rebuilt['Constants'] = block
                    inserted = True
            if not inserted:
                rebuilt['Constants'] = block
            sections.clear()
            sections.update(rebuilt)
    else:
        sections.pop('Constants', None)


def merge_export_controls(staging, destination, scene, previous, imported_source='', *,
                          partial=False, removed_sample_rules=()):
    """Merge external edits in staging; remember generated text only after publishing."""
    marker = staging / 'mod.ini'
    text = marker.read_text(encoding='utf-8-sig')
    sections = _ini_sections(text)
    imported = _ini_sections(imported_source)
    generated = {name: raw.rstrip('\n') + '\n' for name, raw in sections.items()
                 if is_control_section(name)}
    history = json.loads(scene.get('eiem_export_control_baseline', '{}')) if scene is not None else {}
    baseline = _history_lookup(history, destination)
    if scene is not None and not isinstance(scene, dict):
        disk_base, disk_saved_at = _read_disk_control_baseline(destination)
        if disk_base is not None:
            use_disk = baseline is None
            if not use_disk:
                try:
                    import bpy
                    blend_path = getattr(bpy.data, 'filepath', '')
                    if blend_path and Path(blend_path).is_file():
                        use_disk = disk_saved_at > Path(blend_path).stat().st_mtime
                except Exception:
                    pass
            if use_disk:
                baseline = disk_base
    if baseline is None:
        baseline = _renamed_history_entry(history, destination, scene, previous) or {}
    if previous:
        version = previous.get('Mod', 'script_version', fallback='')
        if version not in ('', '1', str(LATEST_INI_SCRIPT_VERSION), '3'):
            raise ValueError('输出目录使用了不支持的 INI 脚本版本：' + version)
        legacy = not version
        existing = _ini_sections((destination / 'mod.ini').read_text(encoding='utf-8-sig'))
        if version == '3' and 'Mod' in sections:
            sections['Mod'] = re.sub(r'(?m)^([ \t]*script_version[ \t]*=[ \t]*)2[ \t]*$', r'\g<1>3', sections['Mod'])

        var_renames = _detect_variable_renames(sections, existing, baseline, previous)
        if var_renames:
            for sec_name in list(sections):
                sections[sec_name] = _rewrite_ini_variables(sections[sec_name], var_renames)
        baseline_working = {
            sec_name: _rewrite_ini_variables(raw, var_renames) if var_renames else raw
            for sec_name, raw in baseline.items()
        }
        generated_rewritten = {
            sec_name: raw.rstrip('\n') + '\n'
            for sec_name, raw in sections.items()
            if is_control_section(sec_name)
        }

        # Build unique semantic lookup maps for Parameter* and Key* sections so renumbering
        # or renaming a section header does not collide unrelated bindings.
        gen_param_by_var = {}
        for sec_name, raw in sections.items():
            var = _parameter_variable(sec_name, raw)
            if var:
                gen_param_by_var[var] = sec_name
        base_param_by_var = {}
        for sec_name, raw in baseline_working.items():
            var = _parameter_variable(sec_name, raw)
            if var:
                base_param_by_var[var] = sec_name

        def _unique_key_map(source_sections):
            counts, mapping = {}, {}
            for sec_name, raw in source_sections.items():
                sem = _key_semantic_id(sec_name, raw)
                if sem is None:
                    continue
                counts[sem] = counts.get(sem, 0) + 1
                mapping[sem] = sec_name
            return {sem: sec_name for sem, sec_name in mapping.items() if counts[sem] == 1}

        gen_key_by_sem = _unique_key_map(sections)
        base_key_by_sem = _unique_key_map(baseline_working)

        matched_base_names = set()
        consumed_gen_params = set()
        consumed_gen_keys = set()

        # Pre-claim exact-name Key* matches first, then unique semantic matches so extra user
        # hotkeys on the same variable stay independent and untouched disk KeySwitch* names stay stable.
        exact_key_targets = {}
        semantic_key_targets = {}
        for sec_name, raw in existing.items():
            if not sec_name.startswith('Key') or sec_name.startswith('Keyframe') or sec_name not in sections:
                continue
            disk_raw = _rewrite_ini_variables(raw, var_renames) if var_renames else raw
            disk_sem = _key_semantic_id(sec_name, disk_raw)
            same_name_sem = _key_semantic_id(sec_name, sections[sec_name])
            if disk_sem is None or same_name_sem is None or disk_sem == same_name_sem:
                exact_key_targets[sec_name] = sec_name
                consumed_gen_keys.add(sec_name)
        for sec_name, raw in existing.items():
            if (not sec_name.startswith('Key') or sec_name.startswith('Keyframe') or
                    sec_name in exact_key_targets):
                continue
            disk_raw = _rewrite_ini_variables(raw, var_renames) if var_renames else raw
            disk_sem = _key_semantic_id(sec_name, disk_raw)
            if disk_sem is None:
                continue
            candidate = gen_key_by_sem.get(disk_sem)
            if candidate is not None and candidate not in consumed_gen_keys:
                semantic_key_targets[sec_name] = candidate
                consumed_gen_keys.add(candidate)

        def _imported_fallback(sec_name):
            if sec_name not in imported:
                return None
            raw_imp = imported[sec_name].rstrip('\n') + '\n'
            return _rewrite_ini_variables(raw_imp, var_renames) if var_renames else raw_imp

        def _next_free_section(prefix):
            stem = re.sub(r'\d+$', '', prefix) or 'Custom'
            suffix = 1
            while f'{stem}{suffix}' in sections or f'{stem}{suffix}' in existing:
                suffix += 1
            return f'{stem}{suffix}'

        # Collect variables referenced by surviving non-widget disk sections (e.g. handwritten
        # [Rule*]/[Action*]/[Binding*]) and handwritten custom [Key*] sections so deleting a
        # Blender switch never orphans them with an undeclared variable.
        custom_disk_refs = set()
        for sec_name, raw in existing.items():
            if not is_control_section(sec_name):
                continue
            disk_raw = _rewrite_ini_variables(raw, var_renames) if var_renames else raw
            if not _is_widget_control_section(sec_name):
                if sec_name in baseline_working and sec_name not in sections and not partial:
                    continue
                custom_disk_refs.update(_INI_VARIABLE_RE.findall(disk_raw))
            elif sec_name.startswith('Key') and not sec_name.startswith('Keyframe'):
                if sec_name in exact_key_targets or sec_name in semantic_key_targets:
                    continue
                disk_sem = _key_semantic_id(sec_name, disk_raw)
                base_candidate = base_key_by_sem.get(disk_sem) if disk_sem is not None else None
                is_from_base = (
                    (sec_name in baseline_working and
                     _key_semantic_id(sec_name, baseline_working[sec_name]) in (None, disk_sem)) or
                    (base_candidate is not None and base_candidate not in exact_key_targets and
                     base_candidate not in semantic_key_targets)
                )
                if not is_from_base and disk_sem is not None:
                    custom_disk_refs.add(disk_sem[0])

        # Process matched Key* sections before unmatched Key* sections so moving a renamed/partial
        # generated Key* to its disk section name frees its old slot for untouched disk keys.
        ordered_existing = [
            (name, existing[name]) for name in existing
            if name in exact_key_targets or name in semantic_key_targets
        ] + [
            (name, existing[name]) for name in existing
            if name not in exact_key_targets and name not in semantic_key_targets
        ]

        for name, raw in ordered_existing:
            if not is_control_section(name):
                continue
            disk_raw = _rewrite_ini_variables(raw, var_renames) if var_renames else raw
            if name in removed_sample_rules and name not in sections:
                imp = imported.get(name, '')
                if (raw.rstrip() != imp.rstrip() and
                        (_normalized_ini_section(name, raw) is None or
                         _normalized_ini_section(name, raw) != _normalized_ini_section(name, imp))):
                    raise ValueError(f'INI 在导入后修改了 [{name}]，无法随停用的材质动画删除。')
                continue

            # Semantic matching for Parameter* sections by variable name.
            if name.startswith('Parameter'):
                disk_var = _parameter_variable(name, disk_raw)
                gen_name = name if name in sections and _parameter_variable(name, sections[name]) == disk_var else (
                    gen_param_by_var.get(disk_var) if disk_var else (name if name in sections else None))
                base_candidate = base_param_by_var.get(disk_var) if disk_var else None
                if base_candidate in matched_base_names:
                    base_candidate = None
                base_name = (name if name in baseline_working and name not in matched_base_names and
                             (_parameter_variable(name, baseline_working[name]) in ('', disk_var))
                             else base_candidate)
                if gen_name and gen_name in sections and gen_name not in consumed_gen_params:
                    consumed_gen_params.add(gen_name)
                    if base_name:
                        matched_base_names.add(base_name)
                    base_raw = baseline_working.get(base_name) if base_name else None
                    if base_raw is None:
                        base_raw = _imported_fallback(name)
                    target_name = name
                    if gen_name != target_name:
                        gen_raw = _rehead_ini_section(sections[gen_name].rstrip('\n') + '\n', target_name)
                        base_for_merge = _rehead_ini_section(base_raw, target_name) if base_raw is not None else None
                    else:
                        gen_raw = sections[gen_name].rstrip('\n') + '\n'
                        base_for_merge = base_raw
                    merged = _merge_control_section(
                        target_name, base_for_merge, disk_raw.rstrip('\n') + '\n', gen_raw,
                        allow_widget_resolution=True)
                    if gen_name != target_name:
                        sections.pop(gen_name, None)
                    if merged is None:
                        sections.pop(target_name, None)
                    else:
                        sections[target_name] = merged
                    continue
                if base_name is not None:
                    matched_base_names.add(base_name)
                    if partial:
                        target_name = _next_free_section(name) if name in sections else name
                        sections[target_name] = (
                            _rehead_ini_section(disk_raw.rstrip('\n') + '\n', target_name)
                            if target_name != name else disk_raw)
                        generated[base_name] = baseline[base_name]
                        continue
                    if disk_var and disk_var in custom_disk_refs:
                        target_name = _next_free_section(name) if name in sections else name
                        sections[target_name] = (
                            _rehead_ini_section(disk_raw.rstrip('\n') + '\n', target_name)
                            if target_name != name else disk_raw)
                        continue
                    base_for_merge = (_rehead_ini_section(baseline_working[base_name], name)
                                      if base_name != name else baseline_working[base_name])
                    _merge_control_section(
                        name, base_for_merge, disk_raw.rstrip('\n') + '\n', None,
                        allow_widget_resolution=True)
                    continue
                if name in sections:
                    # Handwritten custom Parameter* whose section name collides with a different generated Parameter*.
                    target_name = _next_free_section(name)
                    sections[target_name] = _rehead_ini_section(disk_raw.rstrip('\n') + '\n', target_name)
                    continue

            # Semantic matching for Key* sections by bound (variable, type, direction).
            if name.startswith('Key') and not name.startswith('Keyframe'):
                disk_sem = _key_semantic_id(name, disk_raw)
                gen_name = exact_key_targets.get(name) or semantic_key_targets.get(name)
                base_candidate = base_key_by_sem.get(disk_sem) if disk_sem is not None else None
                if base_candidate in matched_base_names:
                    base_candidate = None
                base_name = (
                    (gen_name if gen_name in baseline_working and gen_name not in matched_base_names and
                     (_key_semantic_id(gen_name, baseline_working[gen_name]) in (None, disk_sem)) else None)
                    or (name if name in baseline_working and name not in matched_base_names and
                        (_key_semantic_id(name, baseline_working[name]) in (None, disk_sem)) else None)
                    or base_candidate
                )

                if gen_name is not None:
                    if base_name:
                        matched_base_names.add(base_name)
                    base_raw = baseline_working.get(base_name) if base_name else None
                    if base_raw is None:
                        base_raw = _imported_fallback(name)
                    # Keep the disk section name when it is free (e.g. custom [KeyBra] or partial update),
                    # otherwise follow Blender's target slot (e.g. FREE KeySwitch1 -> NSFW KeySwitch3).
                    target_name = name if (name == gen_name or name not in sections) else gen_name
                    disk_for_merge = (_rehead_ini_section(disk_raw.rstrip('\n') + '\n', target_name)
                                      if target_name != name else disk_raw.rstrip('\n') + '\n')
                    gen_for_merge = (_rehead_ini_section(sections[gen_name].rstrip('\n') + '\n', target_name)
                                     if target_name != gen_name else sections[gen_name].rstrip('\n') + '\n')
                    base_for_merge = (_rehead_ini_section(base_raw, target_name)
                                      if base_raw is not None and base_name != target_name else base_raw)
                    merged = _merge_control_section(
                        target_name, base_for_merge, disk_for_merge, gen_for_merge,
                        allow_widget_resolution=True)
                    if gen_name != target_name:
                        sections.pop(gen_name, None)
                    if merged is None:
                        sections.pop(target_name, None)
                    else:
                        sections[target_name] = merged
                    continue
                if base_name is not None:
                    matched_base_names.add(base_name)
                    if partial:
                        target_name = _next_free_section(name) if name in sections else name
                        sections[target_name] = (
                            _rehead_ini_section(disk_raw.rstrip('\n') + '\n', target_name)
                            if target_name != name else disk_raw)
                        generated[base_name] = baseline[base_name]
                        continue
                    if disk_sem and disk_sem[0] in custom_disk_refs:
                        target_name = _next_free_section(name) if name in sections else name
                        sections[target_name] = (
                            _rehead_ini_section(disk_raw.rstrip('\n') + '\n', target_name)
                            if target_name != name else disk_raw)
                        continue
                    base_for_merge = (_rehead_ini_section(baseline_working[base_name], name)
                                      if base_name != name else baseline_working[base_name])
                    _merge_control_section(
                        name, base_for_merge, disk_raw.rstrip('\n') + '\n', None,
                        allow_widget_resolution=True)
                    continue
                if name in sections:
                    # Disk has a distinct handwritten custom Key* whose positional name collides with a generated Key*.
                    target_name = _next_free_section(name)
                    sections[target_name] = _rehead_ini_section(disk_raw.rstrip('\n') + '\n', target_name)
                    continue

            if name in baseline_working:
                matched_base_names.add(name)
            if partial and name not in sections:
                sections[name] = disk_raw
                if name in baseline:
                    generated[name] = baseline[name]
                continue
            if (legacy and name not in sections and name not in baseline and name not in imported
                    and re.fullmatch(r'(?:RuleShortcut|ActionShortcut|EventShortcut|EventSwitch|KeySwitch)[0-9]+', name)):
                raise ValueError(f'旧版 [{name}] 无法与新的导出范围对应。请先导入原 Mod，或导出到新目录。')
            if name not in sections and name not in baseline_working:
                sections[name] = disk_raw
                continue
            base_raw = baseline_working.get(name)
            if base_raw is None:
                base_raw = _imported_fallback(name)
            merged = _merge_control_section(
                name, base_raw, disk_raw.rstrip('\n') + '\n',
                sections[name].rstrip('\n') + '\n' if name in sections else None,
                allow_widget_resolution=_is_widget_control_section(name))
            if merged is None:
                sections.pop(name, None)
            else:
                sections[name] = merged

        required_vars, anim_speeds, anim_sampled, effect_vars = _section_referenced_variables(sections)
        disk_declared_vars = _declared_ini_variables(existing)
        if var_renames:
            disk_declared_vars = {var_renames.get(v, v) for v in disk_declared_vars}

        for name in baseline_working.keys() - matched_base_names:
            if name in existing:
                continue
            if partial and name not in generated:
                generated[name] = baseline[name]
                continue
            gen_raw = sections.get(name)
            if gen_raw is not None:
                # Never drop a Blender-generated declaration that non-control sections still require.
                if name.startswith('Parameter'):
                    var = _parameter_variable(name, gen_raw)
                    if var and var in required_vars:
                        continue
                elif name.startswith('Key') and not name.startswith('Keyframe'):
                    sem = _key_semantic_id(name, gen_raw)
                    if sem and sem[0] in required_vars and sem[0] not in disk_declared_vars:
                        continue
                elif name.startswith('RuleMaterialSample_'):
                    norm = _normalized_ini_section(name, gen_raw) or {}
                    match = re.fullmatch(r'animation\.sampled\(\s*(\$[A-Za-z_][A-Za-z0-9_]*)\s*\)',
                                         norm.get('when', ''))
                    if match and match[1] in anim_sampled:
                        continue
            merged = _merge_control_section(
                name, baseline_working[name], None,
                gen_raw.rstrip('\n') + '\n' if gen_raw is not None else None,
                allow_widget_resolution=_is_widget_control_section(name))
            if merged is None:
                sections.pop(name, None)

        _merge_constants_section(sections, previous, var_renames, anim_speeds)
        _reconcile_merged_parameters(sections, generated_rewritten, anim_sampled, anim_speeds, effect_vars)
        leading = text[:_CONTROL_SECTION.search(text).start()]
        marker.write_text(leading + '\n\n'.join(raw.rstrip('\n') for raw in sections.values()) + '\n',
                          encoding='utf-8', newline='\n')
    history[str(destination)] = generated
    return json.dumps(history, ensure_ascii=False, separators=(',', ':'))


def control_program_bindings(source):
    if not source:
        return []
    if isinstance(source, dict):
        source = '\n'.join(source.values())
    ini = configparser.ConfigParser(interpolation=None, delimiters=('=',), strict=True)
    ini.optionxform = str
    ini.read_string(source)
    return [dict(ini[s]) for s in ini.sections() if s.startswith('Binding')]


def control_program_materials(source):
    """Keep unchanged materials that are explicitly driven by INI bindings."""
    return {b.get('material', '') for b in control_program_bindings(source)
            if b.get('target', '').startswith('material.')}


def material_parameter_program(source, materials, rule_bindings=()):
    """Compile authored fields into the same INI declarations as hand-written controls."""
    if not materials:
        return source
    from importlib import import_module
    format3 = import_module(_nativepack_name() + '.author_format3')
    ini = configparser.ConfigParser(interpolation=None, delimiters=('=',), strict=True)
    ini.optionxform = str
    ini.read_string(source)
    variables = {ini[s].get('variable') for s in ini.sections() if s.startswith('Parameter')}
    bindings = {(b.get('material'), b.get('property'), b.get('channel', ''))
                for b in [*control_program_bindings(source), *rule_bindings]
                if b.get('target', '').startswith('material.')}
    generated = configparser.ConfigParser(interpolation=None, delimiters=('=',), strict=True)
    generated.optionxform = str
    for mid, specs in sorted(materials.items()):
        for spec in sorted(specs, key=lambda item: (item['property'], item['channel'])):
            prop, channel = spec['property'], spec['channel']
            target = mid, prop, channel
            if target in bindings:
                raise ValueError(f'{mid} 的 {prop} {channel.upper()} 已有 INI 绑定')
            bindings.add(target)
            # The resource reference uses the actual exported ID. Generated
            # control names remain readable even for disambiguated materials.
            stem = re.sub(r'(?:_[0-9a-fA-F]{12,})+$', '', mid)
            stem = re.sub(r'[^A-Za-z0-9_]+', '_', f'{stem}_{prop.lstrip("_")}_{channel}').rstrip('_')
            suffix = stem
            index = 2
            while (f'$mat_{suffix}' in variables or
                   any(prefix + suffix in ini or prefix + suffix in generated
                       for prefix in ('Parameter', 'Rule'))):
                suffix = f'{stem}_{index}'
                index += 1
            variable = f'$mat_{suffix}'
            variables.add(variable)
            label = spec['label'] or f'{prop} {channel.upper()}'.strip()
            widget = spec['widget']
            parameter = dict(variable=variable, type='float', default=format(spec['default'], '.9g'),
                             public='false' if widget == 'INI' else 'true', label=label)
            if widget != 'INI':
                parameter['ui.type'] = widget.lower()
            if widget == 'SLIDER':
                lo, hi = spec['minimum'], spec['maximum']
                if not math.isfinite(lo) or not math.isfinite(hi) or lo >= hi:
                    raise ValueError(f'{label} 的滑块范围无效')
                if not lo <= spec['default'] <= hi:
                    raise ValueError(f'{label} 的默认值必须在滑块范围内')
                parameter.update(min=format(lo, '.9g'), max=format(hi, '.9g'))
            generated['Parameter' + suffix] = parameter
            generated['Rule' + suffix] = format3.material_rule(mid, spec['target'], prop, channel, variable)
    tail = io.StringIO()
    generated.write(tail, space_around_delimiters=False)
    return (source.rstrip() + '\n\n' if source else '') + tail.getvalue()


def part_shape_controls(controls, part_section, bindings):
    channels = {b.get('channel') for b in bindings
                if b.get('target') == 'shape.weight' and b.get('part') == part_section}
    return [control for control in controls
            if not (control.get('_automatic') and control['shape'] in channels)]


def preserved_controls_for_objects(objects):
    import bpy
    import_ids = {str(obj.get('eiem_import_id', '')) for obj in objects
                  if obj.get('eiem_import_id')}
    states = []
    for collection in bpy.data.collections:
        if (collection.get('eiem_collection_role') == 'PACKAGE' and
                str(collection.get('eiem_import_id', '')) in import_ids and
                collection.get('eiem_controls_ini_json')):
            states.append(json.loads(collection['eiem_controls_ini_json']))
    if not states:
        return None
    result = dict(defaults={}, persistent=set(), bindings={}, controls={},
                  visibility={}, program_source={}, program_rule_bindings={},
                  material_sample_rules={},
                  key_switch_enabled=states[0]['key_switch_enabled'] if states else True)
    for state in states:
        for key, value in state.get('program_source', {}).items():
            if key in result['program_source'] and result['program_source'][key] != value:
                raise ValueError('所选 Mod 的控制逻辑段冲突：' + key)
            result['program_source'][key] = value
        result['material_sample_rules'].update(state.get('material_sample_rules', {}))
        for binding in state.get('program_rule_bindings', ()):
            previous = result['program_rule_bindings'].setdefault(binding['id'], binding)
            if previous != binding:
                raise ValueError('所选 Mod 的规则目标冲突：' + binding['id'])
        if state['key_switch_enabled'] != result['key_switch_enabled']:
            raise ValueError('所选导入 Mod 使用了不同的 INI 按键开关设置')
        for key, value in state['defaults'].items():
            if key in result['defaults'] and result['defaults'][key] != value:
                raise ValueError('所选 Mod 对同一运行时变量设置了不同默认值：' + key)
            result['defaults'][key] = value
        result['persistent'].update(state['persistent'])
        for key, value in state['controls'].items():
            if key in result['controls'] and result['controls'][key] != value:
                raise ValueError('所选 Mod 对同一变量设置了不同控制范围：' + key)
            result['controls'][key] = value
        for binding in state['bindings']:
            previous = result['bindings'].get(binding['id'])
            if previous is not None and previous != binding:
                raise ValueError('所选 Mod 的 INI 按键绑定 ID 冲突：' + binding['id'])
            result['bindings'][binding['id']] = binding
        for obj, values in state['visibility'].items():
            result['visibility'].setdefault(obj, {}).update(values)
    result['bindings'] = list(result['bindings'].values())
    return result


def baseline_for(objects, configured, physics_objects=()):
    if configured:
        path = Path(configured).resolve()
        if not (path/'source/manifest.json').is_file():
            raise ValueError('原生来源目录缺少 source/manifest.json：'+str(path))
        return path
    sources = {Path(value).resolve() for value in
               (str(o.get('eiem_author_package', '')).strip() for o in objects) if value}
    if not sources and physics_objects:
        sources = {Path(value).resolve() for value in
                   (str(group.eiem_physics.rig.get('eiem_author_package', '')).strip()
                    for group in physics_objects if group.eiem_physics.rig) if value}
    if len(sources) != 1 or not (next(iter(sources))/'source/manifest.json').is_file():
        raise ValueError('旧工程未保留完整原生来源，请在导出窗口指定包含 source/manifest.json 的解包目录')
    return next(iter(sources))


def material_source_identity(material):
    path = material.get('eiem_target_path', '') or material.get('eiem_source', '')
    asset = material.get('eiem_target_asset', '') or material.get('eiem_name', material.name)
    return str(path).strip(), str(asset).strip()


@lru_cache(maxsize=8)
def _mod_format(text):
    # Only the header declares the package format. A source export can have
    # thousands of unrelated asset entries in its INI.
    header = _ini_sections(text).get('Mod', '')
    ini = configparser.ConfigParser(interpolation=None, strict=False)
    ini.optionxform = str
    ini.read_string(header)
    return ini.get('Mod', 'format', fallback='')


def _is_format3_mod(package):
    marker = package / 'mod.ini'
    return marker.is_file() and _mod_format(marker.read_text(encoding='utf-8-sig')) == '3'


def material_source(primary, material, cache, package_info=None):
    """Resolve the local EFFSOURCE for an imported material's native templates."""
    owner = str(material.get('eiem_author_package', '')).strip()
    if not owner:
        return primary
    package_info = package_info if package_info is not None else {}
    if owner not in package_info:
        package = Path(owner).resolve()
        is_mod = package != primary.package and _is_format3_mod(package)
        package_info[owner] = package, is_mod
    package, is_mod = package_info[owner]
    if package == primary.package:
        return primary
    if is_mod:
        path, asset = material_source_identity(material)
        if primary.find_all('Material', path, asset):
            return primary
        # The mesh and a borrowed Mod material can come from different Prefabs.
        # The material snapshot retains explicit local hints for its dependencies.
        try:
            record = json.loads(material.get('eff_material_import', ''))
        except (TypeError, ValueError):
            return primary
        if not (isinstance(record, dict) and record.get('format') == 'EFF_MATERIAL_IMPORT/1'
                and record.get('source') == path and isinstance(record.get('value'), dict)
                and (record.get('asset') or record['value'].get('m_Name')) == asset):
            return primary
        bindings = record.get('bindings', [])
        if not isinstance(bindings, list):
            return primary
        for hint in dict.fromkeys(row.get('previewSource') for row in bindings
                                 if isinstance(row, dict) and isinstance(row.get('previewSource'), str)):
            donor = Path(hint)
            if not donor.is_absolute() or not (donor / 'source/manifest.json').is_file():
                continue
            donor = donor.resolve()
            if donor == primary.package:
                continue
            if donor not in cache:
                cache[donor] = type(primary)(donor, primary.core)
            if cache[donor].find_all('Material', path, asset):
                return cache[donor]
        return primary
    if package not in cache:
        cache[package] = type(primary)(package, primary.core)
    return cache[package]


def validate_export_material_sources(primary, materials, cache, records=None):
    """Reject material identities that cannot be resolved before publishing.

    Format 3 stores sparse material edits, so scalar-only edits previously
    skipped the native lookup in ``collect_material``.  That allowed an
    invalid ``source.path``/``source.asset`` pair to reach the game, where
    Prefab preparation had to fall back to the untouched native resource.
    """
    sources = {}
    package_info = {}
    for material in materials:
        path, asset = material_source_identity(material)
        if not path or not asset:
            raise ValueError(
                f'{material.name}: Material export is missing its source logical path or asset; '
                're-import the material from a complete EFFSOURCE package')
        try:
            donor = material_source(primary, material, cache, package_info)
            resolved = donor.resolve('Material', path, asset)
            sources[material.as_pointer()] = donor
            if records is not None:
                records[material.as_pointer()] = resolved
        except Exception as error:
            raise ValueError(
                f'{material.name}: Material source could not be resolved in its local EFFSOURCE: '
                + path + '#' + asset +
                '; re-import from the complete Prefab EFFSOURCE') from error
    return sources


def split_material(author):
    vertex_count = author['vertex_count']

    def select_stream(values, vertices):
        if not values:
            return values
        width, remainder = divmod(len(values), vertex_count)
        if remainder:
            raise ValueError('材质拆分遇到与顶点数不匹配的数据流')
        return [value for vertex in vertices
                for value in values[vertex * width:(vertex + 1) * width]]

    for slot, (topology, start, count, base, _, _) in enumerate(author['submeshes']):
        if not count:
            continue
        indices = author['indices'][start:start + count]
        if base:
            indices = [base + index for index in indices]
        vertices = sorted(set(indices))
        if len(indices) != count or vertices[0] < 0 or vertices[-1] >= vertex_count:
            raise ValueError('材质拆分遇到无效的网格索引')

        part = dict(author)
        part['indices'] = indices
        part['index_count'] = count
        part['vertex_count'] = len(vertices)
        part['submeshes'] = [(topology, 0, count, 0, 0, len(vertices))]
        if len(vertices) != vertex_count:
            remap = {vertex: index for index, vertex in enumerate(vertices)}
            part['indices'] = [remap[index] for index in indices]
            for name in ('vertices', 'normals', 'tangents', 'colors'):
                part[name] = select_stream(author[name], vertices)
            part['uvs'] = [select_stream(values, vertices) for values in author['uvs']]
            if author['skin']:
                part['skin'] = [author['skin'][vertex] for vertex in vertices]

            # Preserve every frame and channel, including a frame whose deltas
            # are all on another Part. Actions still address the same channels.
            shape_vertices = []
            shape_frames = []
            for name, first, length, *flags in author['blend_frames']:
                offset = len(shape_vertices)
                for vertex, *delta in author['blend_vertices'][first:first + length]:
                    if vertex in remap:
                        shape_vertices.append((remap[vertex], *delta))
                shape_frames.append((name, offset, len(shape_vertices) - offset, *flags))
            part['blend_vertices'] = shape_vertices
            part['blend_frames'] = shape_frames
        yield slot, part


def inherited_source_material_slot(author_slot, matched_slot=None):
    """Return the source Renderer slot for an inherited split Part.

    ``author_slot`` belongs to the Blender Mesh and is only used to select
    geometry and the author's material while splitting SubMeshes.  When a
    multi-submesh source Renderer matches an author Material to a specific
    source slot (e.g. two-submesh brow/fur meshes), preserve that matched
    slot; otherwise fall back to slot 0.
    """
    if not isinstance(author_slot, int) or isinstance(author_slot, bool) or author_slot < 0:
        raise ValueError('作者材质槽编号无效')
    if isinstance(matched_slot, int) and not isinstance(matched_slot, bool) and matched_slot >= 0:
        return matched_slot
    return 0


def _source_renderer_material_slot(source, target, material_record):
    """Match an author Material to its source Renderer slot index when unambiguous."""
    if not source or not isinstance(target, dict) or not isinstance(material_record, dict):
        return None
    manifest = getattr(source, 'manifest', None) or {}

    def _ref_identity(ref):
        if isinstance(ref, dict):
            ptr = ref.get('pointer')
            if isinstance(ptr, dict):
                ident = ptr.get('identity') or ptr.get('resource')
                if ident:
                    return str(ident).casefold()
                if ptr.get('cab') and ptr.get('pathId') is not None:
                    return f"{ptr['cab']}:{ptr['pathId']}".casefold()
            ident = ref.get('identity') or ref.get('resource')
            if ident:
                return str(ident).casefold()
            if isinstance(ptr, str) and ptr:
                return ptr.casefold()
            native = ref.get('native')
            if isinstance(native, dict) and native.get('cab') and native.get('pathId') is not None:
                return f"{native['cab']}:{native['pathId']}".casefold()
            if ref.get('cab') and ref.get('pathId') is not None:
                return f"{ref['cab']}:{ref['pathId']}".casefold()
            return ''
        return str(ref or '').casefold()

    target_id = _ref_identity(target)
    if not target_id:
        return None
    mat_id = _ref_identity(material_record)
    if not mat_id:
        return None
    matched_slots = set()
    for use in manifest.get('rendererUses', ()):
        if _ref_identity(use.get('mesh')) != target_id:
            continue
        mats = use.get('materials') or ()
        if len(mats) <= 1:
            continue
        for idx, entry in enumerate(mats):
            slot_idx = entry.get('slot', idx) if isinstance(entry, dict) else idx
            if not isinstance(slot_idx, int) or isinstance(slot_idx, bool) or slot_idx < 0:
                slot_idx = idx
            if _ref_identity(entry) == mat_id:
                matched_slots.add(slot_idx)
                break
    return next(iter(matched_slots)) if len(matched_slots) == 1 else None


def apply_part_material_scope(part, original, scope):
    """Keep an imported explicit filter. Ordinary exports only choose a Renderer scope."""
    if not part.get('material') or part.get('additive'):
        return
    if scope in ('legacy', '', None) or (scope == 'visible' and original.get('eiem_legacy_material_scope')):
        part['materialScope'] = 'legacy'
        return
    part['materialScope'] = scope
    if scope == original.get('eiem_material_bindings_scope') and original.get('eiem_material_bindings_json'):
        part['materialBindings'] = json.loads(original['eiem_material_bindings_json'])

def material_fields(tree, overrides, encode):
    def defaults(schema):
        if schema.type == 'string': return ''
        if schema.type == 'TypelessData': return b''
        if schema.type == 'Array' or len(schema.children) == 1 and schema.children[0].type == 'Array': return []
        if schema.children: return {c.name: defaults(c) for c in schema.children}
        return 0
    before = {key: encode(tree[key]) for key in tree.data}
    for key, value in overrides.items():
        if key.startswith('texture.'): continue
        if key == 'render_queue':
            # Queue is a Material field, not a shader float. Updating an
            # editor helper such as _QueueOffset does not update this field.
            try:
                queue = int(str(value))
            except (TypeError, ValueError) as error:
                raise ValueError('渲染队列必须是整数：'+str(value)) from error
            if queue != -1 and not 0 <= queue <= 5000:
                raise ValueError('渲染队列须为 -1（使用 Shader 默认值）或 0 至 5000')
            tree.set('m_CustomRenderQueue', queue)
            continue
        kind, _, prop = key.partition('.')
        if kind in ('texture_scale', 'texture_offset'):
            entries = tree['m_SavedProperties']['m_TexEnvs'].items()
            entry = next((p for p in entries if p['first'].data == prop), None)
            if entry is None:
                envs = tree['m_SavedProperties']['m_TexEnvs']
                row = defaults(envs.array_node().schema.children[1])
                row['first'] = prop
                row['second'].update(m_Texture=dict(m_FileID=0,m_PathID=0),
                                     m_Scale=dict(x=1.,y=1.),m_Offset=dict(x=0.,y=0.))
                envs.set_items(entries + [row])
                entry = tree['m_SavedProperties']['m_TexEnvs'].items()[-1]
            values = [float(x) for x in str(value).split(',')]
            if len(values) != 2 or not all(math.isfinite(x) for x in values):
                raise ValueError('贴图缩放和偏移需要两个有限分量：'+key)
            entry['second'].set('m_Scale' if kind == 'texture_scale' else 'm_Offset',
                                dict(zip(('x','y'), values)))
            continue
        if kind == 'keyword':
            enabled = str(value).strip().lower()
            if enabled not in ('0', '1', 'false', 'true'):
                raise ValueError('Shader keyword 必须为 0/1 或 false/true：'+key)
            if not prop or any(character.isspace() for character in prop):
                raise ValueError('Shader keyword 名称无效：'+key)
            enabled = enabled in ('1', 'true')
            if 'm_ValidKeywords' in tree.data:
                valid = tree['m_ValidKeywords']
                names = [item.data for item in valid.items()]
                updated = names + [prop] if enabled and prop not in names else names
                if not enabled:
                    updated = [name for name in names if name != prop]
                if updated != names:
                    valid.set_items(updated)
                if 'm_InvalidKeywords' in tree.data:
                    invalid = tree['m_InvalidKeywords']
                    names = [item.data for item in invalid.items()]
                    if prop in names:
                        invalid.set_items([name for name in names if name != prop])
            elif 'm_ShaderKeywords' in tree.data:
                names = tree['m_ShaderKeywords'].data.split()
                updated = names + [prop] if enabled and prop not in names else names
                if not enabled:
                    updated = [name for name in names if name != prop]
                if updated != names:
                    tree.set('m_ShaderKeywords', ' '.join(updated))
            else:
                raise ValueError('原生材质没有 Shader keyword 字段：'+key)
            continue
        if kind == 'tag':
            entries = tree['stringTagMap'].items()
            entry = next((item for item in entries if item['first'].data == prop), None)
            if entry is None:
                tree['stringTagMap'].set_items(entries + [dict(first=prop, second=str(value))])
            elif entry['second'].data != str(value):
                entry.set('second', str(value))
            continue
        maps = {'float': 'm_Floats', 'int': 'm_Ints', 'value4': 'm_Colors', 'color': 'm_Colors'}
        if kind not in maps:
            raise ValueError('尚未支持的材质字段修改：'+key)
        entries = tree['m_SavedProperties'][maps[kind]].items()
        entry = next((p for p in entries if p['first'].data == prop), None)
        if entry is None:
            default = dict(r=0.,g=0.,b=0.,a=0.) if kind in ('value4','color') else 0
            tree['m_SavedProperties'][maps[kind]].set_items(entries + [dict(first=prop,second=default)])
            entry = tree['m_SavedProperties'][maps[kind]].items()[-1]
        if kind in ('float', 'int'):
            number = float(value) if kind == 'float' else int(value)
            if not math.isfinite(number):
                raise ValueError('材质数值必须为有限值：'+key)
            entry.set('second', number)
        else:
            values = [float(x) for x in value.split(',')]
            if len(values) != 4 or not all(math.isfinite(x) for x in values):
                raise ValueError('材质向量需要四个有限分量：'+key)
            entry.set('second', dict(zip(('r','g','b','a'), values)))
    changed = {}
    for key in tree.data:
        encoded = encode(tree[key])
        if encoded != before[key]:
            changed[key] = encoded
    return changed


def native_material_fields(source, native, overrides, encode):
    # Shader fields depend on exact source bytes and scalar/keyword settings.
    # Texture bindings are resolved separately, on every export.
    source.file(native)
    source_hash = source.rows[native['native']['cab']]['snapshot']['sha256']
    settings = tuple(sorted((key, value) for key, value in overrides.items()
                            if not key.startswith('texture.')))
    key = (native['identity'], source_hash, native['native']['typeHash'], settings, encode)
    cached = _NATIVE_MATERIAL_FIELDS_CACHE.get(key)
    if cached is not None:
        return cached
    fields = material_fields(source.tree(native), overrides, encode)
    _NATIVE_MATERIAL_FIELDS_CACHE[key] = fields
    while len(_NATIVE_MATERIAL_FIELDS_CACHE) > 128:
        _NATIVE_MATERIAL_FIELDS_CACHE.pop(next(iter(_NATIVE_MATERIAL_FIELDS_CACHE)))
    return fields

def material_id(material):
    stored = str(material.get('eiem_native_id', ''))
    return stored or 'Material'+token(material.get('eiem_section', material.name)).removeprefix('Material')


def material_ids(materials):
    """Keep source-local section names from aliasing distinct Blender materials.

    Normal imports retain their familiar section ID. A copied material or a
    second source package can carry the same section, so assign a stable ID
    once and keep it in the .blend for subsequent partial exports.
    """
    result, used = {}, {}
    for material in sorted(materials, key=lambda item: item.name):
        mid = material_id(material)
        if mid in used and used[mid] is not material:
            source = '|'.join(str(material.get(key, '')) for key in
                              ('eiem_author_package', 'eiem_source', 'eiem_target_asset'))
            suffix = hashlib.sha256((source + '|' + material.name).encode('utf-8')).hexdigest()[:12]
            mid = mid + '_' + suffix
        if mid in used:
            raise ValueError('不同材质的导出 ID 冲突：' + material.name)
        material['eiem_native_id'] = mid
        used[mid] = material
        result[material.as_pointer()] = mid
    return result


def shape_controls(addon, obj, include_hotkeys):
    """Serialize the validated author controls using their native channel names."""
    addon.sync_new_shape_controls(obj)
    result = []
    for control in obj.data.eiem_shape_controls:
        record = dict((key, getattr(control, key)) for key in
                      ('shape', 'enabled', 'identity', 'variable', 'label', 'default',
                       'minimum', 'maximum', 'hotkey_increase',
                       'hotkey_decrease', 'hotkey_speed'))
        record['_automatic'] = control.automatic
        if not control.enabled:
            result.append(record)
            continue
        keys = obj.data.shape_keys
        key = keys.key_blocks.get(control.shape) if keys else None
        if key is None or key == keys.reference_key:
            raise ValueError('形态键控制缺少有效频道：' + obj.name + ' / ' + control.shape)
        record['shape'] = addon.shape_channel_name(obj, key)
        if control.automatic:
            record['default'], record['minimum'], record['maximum'] = (
                key.value, key.slider_min, key.slider_max)
        if not include_hotkeys:
            record['hotkey_increase'] = record['hotkey_decrease'] = ''
        result.append(record)
    return result

def _texture_image_signature(addon, image, source_color_space, source_format):
    """Identify one image snapshot for the duration of an export."""
    try:
        pointer = int(image.as_pointer())
    except (AttributeError, TypeError, ValueError):
        pointer = id(image)
    try:
        source = str(addon.image_absolute_path(image) or '')
    except (AttributeError, RuntimeError, TypeError, ValueError):
        source = str(getattr(image, 'filepath', '') or '')
    stamp = None
    if source:
        try:
            stat_result = Path(source).stat()
            stamp = (stat_result.st_mtime_ns, stat_result.st_size)
        except OSError:
            pass
    revision = getattr(addon, '_owner_revision', lambda value: None)(image)
    return (pointer, source, stamp, revision,
            str(image.get('eiem_mipmaps', 'true')),
            int(source_color_space),
            str(source_format),
            str(image.get('eiem_filter', '1')),
            str(image.get('eiem_wrap', '0')),
            str(image.get('eiem_aniso', '1')),
            str(image.get('eiem_mip_bias', '0')))


def texture_bitmap(path):
    from PIL import Image
    with Image.open(path) as image:
        return image.convert('RGBA')


def _texture_compression_cache_root():
    return (shared_resources.metadata_root() / 'texture-cache' / 'bcn-v1').resolve()


def _file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _texture_compressor_identity(texconv):
    global _NATIVE_TEXTURE_COMPRESSION_CODE_HASH
    if _NATIVE_TEXTURE_COMPRESSION_CODE_HASH is None:
        try:
            _NATIVE_TEXTURE_COMPRESSION_CODE_HASH = _file_sha256(texture_compression.__file__)
        except (AttributeError, OSError, TypeError, ValueError):
            _NATIVE_TEXTURE_COMPRESSION_CODE_HASH = 'unknown-compressor-code'

    path = Path(texconv).expanduser().resolve()
    try:
        stat_result = path.stat()
        fingerprint = (str(path), stat_result.st_size, stat_result.st_mtime_ns)
    except OSError:
        fingerprint = (str(path), None, None)
    tool_hash = _NATIVE_TEXTURE_COMPRESSOR_HASHES.get(fingerprint)
    if tool_hash is None:
        try:
            tool_hash = _file_sha256(path)
        except OSError:
            tool_hash = str(path)
        if len(_NATIVE_TEXTURE_COMPRESSOR_HASHES) >= 16:
            _NATIVE_TEXTURE_COMPRESSOR_HASHES.clear()
        _NATIVE_TEXTURE_COMPRESSOR_HASHES[fingerprint] = tool_hash
    value = '\0'.join((_NATIVE_TEXTURE_COMPRESSION_CODE_HASH, tool_hash))
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _texture_compression_cache_key(source_pixels_hash, width, height, mipmaps,
                                   source_format, color_space, texconv, *, flip_y):
    identity = dict(
        version=3, sourcePixels=source_pixels_hash, width=width, height=height,
        mipmaps=bool(mipmaps), sourceFormat=str(source_format),
        colorSpace=int(color_space), flipY=bool(flip_y),
        compressor=_texture_compressor_identity(texconv))
    encoded = json.dumps(identity, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _read_texture_compression_cache(key, expected_size):
    path = _texture_compression_cache_root() / (key + '.bcncache')
    try:
        data = path.read_bytes()
    except OSError:
        return None
    header_size = len(_NATIVE_TEXTURE_COMPRESSION_CACHE_MAGIC) + 32
    payload = data[header_size:]
    valid = (
        data.startswith(_NATIVE_TEXTURE_COMPRESSION_CACHE_MAGIC) and
        len(data) == header_size + expected_size and
        sha256_bytes(payload) == data[len(_NATIVE_TEXTURE_COMPRESSION_CACHE_MAGIC):header_size]
    )
    if not valid:
        try:
            path.unlink()
        except OSError:
            pass
        return None
    try:
        os.utime(path, None)
    except OSError:
        pass
    return payload


def _write_texture_compression_cache(key, payload):
    payload = bytes(payload)
    if len(payload) > _NATIVE_TEXTURE_COMPRESSION_CACHE_BYTES:
        return
    root = _texture_compression_cache_root()
    temporary = None
    try:
        root.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=key + '.', suffix='.tmp', dir=root)
        temporary = Path(name)
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(_NATIVE_TEXTURE_COMPRESSION_CACHE_MAGIC)
            stream.write(sha256_bytes(payload))
            stream.write(payload)
        os.replace(temporary, root / (key + '.bcncache'))
    except OSError:
        pass
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _prune_texture_compression_cache():
    try:
        files = list(_texture_compression_cache_root().glob('*.bcncache'))
        entries = []
        for path in files:
            try:
                stat_result = path.stat()
            except OSError:
                continue
            entries.append((stat_result.st_mtime_ns, stat_result.st_size, path))
        entries.sort(key=lambda entry: entry[0])
        total = sum(size for _, size, _ in entries)
        for _, size, path in entries:
            if total <= _NATIVE_TEXTURE_COMPRESSION_CACHE_BYTES:
                break
            try:
                path.unlink()
                total -= size
            except OSError:
                continue
    except OSError:
        pass


def _compress_texture_blocks(base_pixels, width, height, mipmaps,
                             source_format, color_space, texconv,
                             source_pixels_hash=None):
    target = texture_compression.target_format(source_format, color_space, width=width, height=height)
    mip_count = max(width, height).bit_length() if mipmaps else 1
    expected_size = texture_compression._mip_extent(
        width, height, mip_count, target)
    pixels_hash = source_pixels_hash or sha256_bytes(base_pixels).hex().upper()
    # The game's DDS row orientation is vertically flipped relative to Blender pixels.
    flip_y = True
    key = _texture_compression_cache_key(
        pixels_hash, width, height, mipmaps, source_format, color_space, texconv,
        flip_y=flip_y)
    cached = _read_texture_compression_cache(key, expected_size)
    if cached is not None:
        return dict(pixels=cached, format=target['name'], formatId=target['unity'],
                    width=width, height=height, mipCount=mip_count)
    converted = texture_compression.compress_rgba(
        base_pixels, width, height, mipmaps, source_format, color_space,
        texconv, flip_y=flip_y)
    if len(converted.get('pixels', b'')) == expected_size:
        _write_texture_compression_cache(key, converted['pixels'])
    return converted


def _encoded_texture_payload(addon, image, disk, temporary, section, source_format, color_space):
    packed = getattr(image, 'packed_file', None)
    clean = not getattr(image, 'is_dirty', False)
    # Multi-file images can change without changing their first packed file.
    single_source = getattr(image, 'source', 'FILE') == 'FILE'
    encoded = bytes(packed.data) if clean and single_source and packed is not None else None
    if clean and single_source and packed is None and disk.is_file():
        encoded = disk.read_bytes()
    compressor = shared_resources.native_tool_file('texconv.exe')
    mipmaps = str(image.get('eiem_mipmaps', 'true')) == 'true'
    key = None
    if encoded is not None:
        key = (sha256_bytes(encoded), packed is not None, mipmaps, source_format, color_space,
               getattr(getattr(image, 'colorspace_settings', None), 'name', ''),
               getattr(image, 'alpha_mode', ''),
               _texture_compressor_identity(compressor))
        cached = _TEXTURE_PAYLOAD_CACHE.pop(key, None)
        if cached is not None:
            _TEXTURE_PAYLOAD_CACHE[key] = cached
            return cached
    if encoded is None or packed is not None:
        png = Path(temporary) / (hashlib.sha256(section.encode()).hexdigest() + '.png')
        addon.write_texture(png, image)
        with texture_bitmap(png) as mip:
            width, height = mip.size
            pixels = texture_compression.rgba_pixels_top_down(mip)
    else:
        with texture_bitmap(io.BytesIO(encoded)) as mip:
            width, height = mip.size
            pixels = texture_compression.rgba_pixels_top_down(mip)
    digest = sha256_bytes(pixels).hex().upper()
    payload = dict(_compress_texture_blocks(
        pixels, width, height, mipmaps, source_format, color_space, compressor, digest),
        sourcePixelsHash=digest)
    if key is not None and len(payload['pixels']) <= _TEXTURE_PAYLOAD_CACHE_BYTES:
        _TEXTURE_PAYLOAD_CACHE[key] = payload
        size = sum(len(row['pixels']) for row in _TEXTURE_PAYLOAD_CACHE.values())
        while len(_TEXTURE_PAYLOAD_CACHE) > 128 or size > _TEXTURE_PAYLOAD_CACHE_BYTES:
            size -= len(_TEXTURE_PAYLOAD_CACHE.pop(next(iter(_TEXTURE_PAYLOAD_CACHE)))['pixels'])
    return payload


def _texture_resource_id(section, image, color_space, target, width, height,
                         mip_count, settings):
    """Share one author image across bindings with identical sampling semantics."""
    section = str(image.get('eiem_section', '') or section).strip()
    owner = str(image.get('eiem_author_package', '')).replace('\\', '/').casefold()
    profile = '\0'.join((
        owner, section.casefold(), str(color_space), target['name'],
        str(width), str(height), str(mip_count), str(settings['filter']),
        str(settings['wrap']), str(settings['aniso']), str(settings['mipBias']),
    ))
    label = section.removeprefix('Texture') or Path(
        getattr(image, 'filepath', '') or image.name).stem or image.name
    suffix = hashlib.sha256(profile.encode('utf-8')).hexdigest()[:12]
    return 'Texture' + token(label)[:70] + '_' + suffix


def _texture_author_profile(source, native, property_name, image):
    """Retain an imported Texture declaration; a Material slot is a default."""
    pointer = next((row['pointer'] for row in native['details']['textures']
                    if row['property'] == property_name), None)
    if pointer is None:
        raise ValueError('原生材质没有此贴图槽：' + property_name)
    path = str(image.get('eiem_target_path', '') or '').strip()
    asset = str(image.get('eiem_target_asset', '') or '').strip()
    if path or asset:
        if not path or not asset or not _is_logical_resource_path(path):
            raise ValueError('作者 Texture 的逻辑来源不完整：' + image.name)
        # A clean DDS with explicit sampling semantics does not require this
        # template's pixels or an offline snapshot. Runtime resolves the
        # declared identity in the current game when the resource is needed.
        candidates = source.find_all('Texture2D', path, asset) if hasattr(source, 'find_all') else None
        template = {} if candidates is not None and not candidates else source.resolve('Texture2D', path, asset)
        details = template.get('details') or {}
    else:
        if pointer['isNull']:
            pointer = next((row['pointer'] for row in native['details']['textures']
                            if not row['pointer']['isNull'] and row['pointer'].get('identity')), None)
            if pointer is None:
                raise ValueError('材质来源没有可用的 Texture2D 结构模板：' + property_name)
        template = source.resolve_identity(pointer['identity'])
        path, asset = template['logicalPath'], template['name']
        details = template.get('details') or {}
    if 'eiem_linear' in image:
        linear = str(image['eiem_linear']).lower()
        if linear not in ('true', 'false', '1', '0'):
            raise ValueError('作者 Texture 的 Linear 设置无效：' + image.name)
        color_space = 0 if linear in ('true', '1') else 1
    else:
        color_space = details.get('colorSpace')
    if color_space not in (0, 1):
        raise ValueError('源贴图缺少有效的 sRGB/Linear 元数据：' + path)
    return dict(sourcePath=path, sourceAsset=asset, colorSpace=color_space,
                sourceFormat=details.get('format'))


def collect_material(addon, source, mat, images, textures, temporary, encode,
                     existing=None, texture_only=False, mid=None,
                     texture_cache=None, include_native_fields=True,
                     texture_inputs=None, force=True):
    texture_cache = texture_cache if texture_cache is not None else {}
    mid = mid or material_id(mat)
    matpath, matasset = material_source_identity(mat)
    values, _ = addon.material_override_payload(mat, images, force=force)
    if values is None:
        return None
    props = dict(line.split('=', 1) for line in values if '=' in line)
    overrides = {k: v for k, v in props.items() if k not in
                 ('format', 'version', 'overrides', 'source', 'name', 'shader')}
    # A published authored slot remains exportable even when Blender's baseline
    # now equals its path. Original inherited slots have no published binding.
    if texture_only and existing is not None and mid in existing:
        bindings = addon.parse_json_property(mat, 'eiem_texture_sections_json', {})
        for key in existing[mid]:
            if not key.startswith('texture.') or key in overrides:
                continue
            value = str(mat.get('eiem_' + key, '')).strip()
            if value and not _is_logical_resource_path(value):
                overrides[key] = addon.resolve_material_texture(mat, key, value, images, bindings)
    needs_texture_template = any(key.startswith('texture.') for key in overrides)
    native = None
    if (include_native_fields and not texture_only) or needs_texture_template:
        native = source.resolve('Material', matpath, matasset)
    edits = []
    for key, section in overrides.items():
        if not key.startswith('texture.'):
            continue
        prop = key.removeprefix('texture.')
        image = images[section]
        profile = _texture_author_profile(source, native, prop, image)
        color_space, source_format = profile['colorSpace'], profile['sourceFormat']
        disk = Path(addon.image_absolute_path(image)) if hasattr(addon, 'image_absolute_path') else Path(image.filepath)
        is_dds = disk.suffix.casefold() == '.dds'
        if not is_dds and (not isinstance(source_format, str) or not source_format):
            raise ValueError('源贴图缺少 Texture2D 格式元数据：' + profile['sourcePath'])
        # DDS describes its own encoding. Native template formats must not
        # split its cache or change the compression of a block-sized DDS.
        cache_key = _texture_image_signature(addon, image, color_space,
                                             'DDS' if is_dds else source_format)
        payload = texture_cache.get(cache_key)
        if payload is None:
            settings = dict(colorSpace=color_space,
                            filter=int(image.get('eiem_filter',1)), wrap=int(image.get('eiem_wrap',0)),
                            aniso=int(image.get('eiem_aniso',1)), mipBias=float(image.get('eiem_mip_bias',0)))
            if is_dds:
                packed = getattr(image, 'packed_file', None)
                if packed is not None:
                    try:
                        dds_bytes = bytes(packed.data)
                    except (AttributeError, TypeError, ValueError) as error:
                        raise ValueError('无法读取打包的 DDS 文件：' + str(disk)) from error
                elif disk.is_file():
                    dds_bytes = disk.read_bytes()
                else:
                    raise ValueError('DDS 文件不存在：' + str(disk))
                parsed = texture_compression.parse_source_dds(dds_bytes)
                if getattr(image, 'is_dirty', False):
                    png = Path(temporary)/(hashlib.sha256(section.encode()).hexdigest()+'.png')
                    addon.write_texture(png, image)
                    with texture_bitmap(png) as mip:
                        width, height = mip.size
                        base_pixels = texture_compression.rgba_pixels_top_down(mip)
                    source_pixels_hash = sha256_bytes(base_pixels).hex().upper()
                    converted = _compress_texture_blocks(
                        base_pixels, width, height,
                        str(image.get('eiem_mipmaps', 'true' if parsed['mipCount'] > 1 else 'false')) == 'true',
                        parsed['format'], color_space,
                        shared_resources.native_tool_file('texconv.exe'),
                        source_pixels_hash)
                    payload = dict(converted, pixelLabel=token(disk.stem or image.name),
                                   sourcePixelsHash=source_pixels_hash, ddsHash=None,
                                   ddsSourcePath=None, **settings)
                elif parsed['format'] != 'RGBA32' and texture_compression.requires_uncompressed(
                        parsed['width'], parsed['height']):
                    converted = texture_compression.decompress_narrow_dds(
                        dds_bytes, parsed, shared_resources.native_tool_file('texconv.exe'))
                    payload = dict(converted, pixelLabel=token(disk.stem or image.name),
                                   sourcePixelsHash=sha256_bytes(parsed['pixels']).hex().upper(),
                                   ddsHash=None, ddsSourcePath=None, **settings)
                else:
                    dds_hash = sha256_bytes(dds_bytes).hex().upper()
                    dds_source = disk
                    if packed is not None:
                        dds_source = Path(temporary) / 'dds-passthrough' / (dds_hash + '.dds')
                        dds_source.parent.mkdir(parents=True, exist_ok=True)
                        dds_source.write_bytes(dds_bytes)
                    source_pixels_hash = sha256_bytes(parsed['pixels']).hex().upper()
                    payload = dict(parsed, pixelLabel=token(disk.stem or image.name),
                                   sourcePixelsHash=source_pixels_hash, ddsHash=dds_hash,
                                   ddsSourcePath=str(dds_source), **settings)
            else:
                converted = _encoded_texture_payload(
                    addon, image, disk, temporary, section, source_format, color_space)
                payload = dict(converted,
                               pixelLabel=token(disk.stem or Path(image.name).stem or image.name),
                               ddsHash=None, ddsSourcePath=None, **settings)
            texture_cache[cache_key] = payload
        target = dict(name=payload['format'], unity=payload['formatId'])
        settings = dict(colorSpace=color_space,
                        filter=int(image.get('eiem_filter',1)), wrap=int(image.get('eiem_wrap',0)),
                        aniso=int(image.get('eiem_aniso',1)), mipBias=float(image.get('eiem_mip_bias',0)))
        tid = _texture_resource_id(section, image, color_space, target,
                                   payload['width'], payload['height'], payload['mipCount'], settings)
        # The game texture is a template, not the identity of an authored
        # override. One author image/profile is shared across all material bindings.
        record = dict(payload, id=tid, section=tid,
                      sourcePath=profile['sourcePath'], sourceAsset=profile['sourceAsset'])
        if tid in textures and any(textures[tid][key] != record[key] for key in
                                   ('pixels', 'pixelLabel', 'format', 'formatId',
                                    'sourcePixelsHash', 'width', 'height', 'mipCount',
                                    'ddsHash', 'colorSpace', 'filter', 'wrap', 'aniso', 'mipBias')):
            raise ValueError('同一作者材质的纹理绑定在导出期间发生冲突：' + mid + ' / ' + prop)
        textures[tid] = record
        if texture_inputs is not None:
            inputs = texture_inputs.setdefault(tid, {})
            if payload.get('ddsSourcePath'):
                prior_hash = inputs.get('dds_hash')
                if prior_hash and prior_hash != payload['ddsHash']:
                    raise ValueError('同一作者贴图身份对应不同 DDS 文件：' + tid)
                inputs['dds_path'] = Path(payload['ddsSourcePath'])
                inputs['dds_hash'] = payload['ddsHash']
        edits.append(dict(property=prop, texture=tid))
    author_values = list(values)
    return dict(id=mid, sourcePath=matpath, sourceAsset=matasset,
                nativeTypeHash=(native['native']['typeHash'] if native else '00' * 16),
                textureEdits=edits,
                authorData=format_io.bind_effmat_texture_ids(
                    ('\n'.join(author_values) + '\n').encode('utf-8'), edits),
                fieldData=(native_material_fields(source, native, overrides, encode)
                           if include_native_fields and not texture_only else {}))


def _replace_published_file(source, destination):
    # ReplaceFile preserves the runtime reader's delete-shared old snapshot.
    # MoveFileEx (used by os.replace) can reject that pinned block-store file.
    if os.name == 'nt' and Path(destination).is_file():
        import ctypes
        from ctypes import wintypes
        api = ctypes.WinDLL('kernel32', use_last_error=True)
        api.ReplaceFileW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR,
                                    wintypes.LPCWSTR, wintypes.DWORD,
                                    ctypes.c_void_p, ctypes.c_void_p]
        api.ReplaceFileW.restype = wintypes.BOOL
        if not api.ReplaceFileW(str(destination), str(source), None, 0, None, None):
            raise OSError(ctypes.get_last_error(), 'Mod 文件原子发布失败：' + str(destination))
    else:
        os.replace(source, destination)


def package_changes(staging, destination, previous, candidate):
    """Compare a validated candidate with the previous publication's inventory."""
    staging, destination = Path(staging), Path(destination)
    old_files = previous['_files'] if previous is not None else set()
    new_files = candidate['_files']

    changed = [name for name in sorted(new_files) if not same_export_bytes(staging/name, destination/name)]
    removed = sorted(old_files - new_files)
    return changed, removed


def same_export_bytes(a, b):
    if not a.is_file() or not b.is_file():
        return False
    if os.path.samefile(a, b):
        return True
    if a.stat().st_size != b.stat().st_size:
        return False
    with a.open('rb') as first, b.open('rb') as second:
        while True:
            chunk = first.read(1024*1024)
            if chunk != second.read(1024*1024):
                return False
            if not chunk:
                return True


def _prepare_publication_file(source, destination):
    """Stage an immutable resource by hardlink where the filesystem allows."""
    source, destination = Path(source), Path(destination)
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)


def publication_inventory(root):
    """Identify owned files safely, even when old resources need repairing.

    Only the new candidate must pass payload validation. A missing scaffold or
    edited DDS in the old output must not prevent publishing a complete repair.
    """
    root = Path(root).resolve()
    marker = root / 'mod.ini'
    if not marker.is_file():
        return None
    ini = configparser.ConfigParser(interpolation=None, delimiters=('=',), strict=True)
    ini.optionxform = str
    with marker.open(encoding='utf-8-sig') as stream:
        ini.read_file(stream)
    if ini.get('Mod', 'format', fallback='') != '3':
        raise ValueError('Format 3 发布目标包含其他格式 Mod')
    if not ini.get('Mod', 'id', fallback='').strip():
        raise ValueError('Format 3 发布目标缺少 Mod ID')
    mod_type = ini.get('Mod', 'type', fallback='')
    if mod_type not in ('', 'effect'):
        raise ValueError('Format 3 发布目标的 Mod 类型无效')
    files = {'mod.ini'}
    for section in ini.sections():
        if not section.startswith(('Mesh', 'Material', 'Texture', 'Skeleton',
                                   'ShapeAnimation', 'EffectAttachment', 'Resource')):
            continue
        for key in ('path', 'dds'):
            value = ini[section].get(key)
            if value is None:
                continue
            if (not value or re.search(r'[\\:\x00-\x1f]', value)
                    or any(part in ('', '.', '..') for part in value.split('/'))):
                raise ValueError('Format 3 发布目标资源路径无效：' + value)
            path = (root / value).resolve()
            if root not in path.parents:
                raise ValueError('Format 3 发布目标资源路径超出 Mod：' + value)
            if path.is_file():
                files.add(path.relative_to(root).as_posix())
    panel_fields = ('gui_script', 'gui_key', 'gui_enabled')
    panel = {key: ini['Mod'][key] for key in panel_fields if key in ini['Mod']}
    return dict(format=3, modId=ini['Mod']['id'], modType=mod_type, _files=files, _panel=panel)


def preserve_panel_declaration(marker, panel):
    """Keep the optional author panel when republishing generated resources."""
    if not panel:
        return
    text = marker.read_text(encoding='utf-8-sig')
    start = re.search(r'^\[Mod\][ \t]*\n', text, re.M)
    if not start:
        return
    match = re.search(r'^\[', text[start.end():], re.M)
    end = start.end() + match.start() if match else len(text)
    section = text[start.end():end]
    fields = ''.join(f'{key}={value}\n' for key, value in panel.items()
                     if not re.search(rf'^[ \t]*{key}[ \t]*=', section, re.M))
    if fields:
        marker.write_text(text[:start.end()] + fields + text[start.end():],
                          encoding='utf-8', newline='\n')


def publish(staging, destination, reader, previous=None, candidate=None, *, changes=None):
    staging = Path(staging).resolve()
    destination = Path(destination).resolve()
    if previous is None:
        previous = publication_inventory(destination)
    if candidate is None:candidate = reader(staging)
    if previous and previous['modId'] == candidate.get('modId'):
        preserve_panel_declaration(staging/'mod.ini', previous.get('_panel', {}))
    for name in candidate['_files']:
        if destination not in (destination / name).resolve().parents:
            raise ValueError('导出资源路径超出输出目录：' + name)
    changed, removed = package_changes(staging, destination, previous, candidate)
    if changes is not None:
        changes.update(changed=tuple(changed), removed=tuple(removed))
    if not changed and not removed:
        return previous if previous is not None else candidate
    release = getattr(reader, 'release_files', None)
    if release:
        release([root/name for root in (destination,staging) for name in changed + removed])
    # Keep the Mod directory identity: Windows readers/file browsers may retain
    # a handle which forbids renaming it. Prepare only changed payloads on the
    # same volume; replace each complete file atomically, then publish INI last.
    # Native generation publication still happens only after compilation.
    destination.mkdir(parents=True, exist_ok=True)
    pending = Path(tempfile.mkdtemp(prefix='.'+destination.name+'.publish-', dir=destination.parent))
    if pending.resolve().parent != destination.parent:
        raise ValueError('导出临时路径超出输出父目录')
    backup = pending/'backup'
    applied = []
    cleanup = True
    try:
        for name in changed:
            output = pending/'new'/name
            output.parent.mkdir(parents=True, exist_ok=True)
            _prepare_publication_file(staging/name, output)
        for name in changed:
            original = destination/name
            if original.is_file():
                saved = backup/name
                saved.parent.mkdir(parents=True, exist_ok=True)
                _prepare_publication_file(original, saved)
        for name in removed:
            saved = backup/name
            saved.parent.mkdir(parents=True, exist_ok=True)
            os.replace(destination/name, saved)
            applied.append(name)
        for name in sorted(changed, key=lambda value: value == 'mod.ini'):
            output = destination/name
            output.parent.mkdir(parents=True, exist_ok=True)
            _replace_published_file(pending/'new'/name, output)
            applied.append(name)
        return candidate
    except Exception as error:
        try:
            for name in reversed(applied):
                saved = backup/name
                if saved.is_file():
                    _replace_published_file(saved, destination/name)
                else:
                    (destination/name).unlink()
        except Exception as rollback:
            cleanup = False
            raise RuntimeError('导出失败且回滚未完成，原文件备份保留在 '+str(backup)+
                               '：'+str(error)+'；'+str(rollback)) from error
        raise
    finally:
        if cleanup:
            shutil.rmtree(pending, ignore_errors=True)


@contextlib.contextmanager
def _export_temporary_directory(resource_cache, destination, **options):
    """Keep complete Format 3 staging separate from installed Mods."""
    package_parent = Path(destination).resolve().parent
    staging_parent = package_parent / '.eff-export-staging'
    cleanup_parent = False
    if package_parent.is_dir():
        staging_parent.mkdir(exist_ok=True)
        options['dir'] = str(staging_parent)
        cleanup_parent = True
    try:
        with tempfile.TemporaryDirectory(**options) as temporary:
            try:
                yield temporary
            finally:
                frozen = resource_cache.get('__frozen_files__', {})
                for stream, _signature, _result in frozen.values():
                    stream.close()
                frozen.clear()
    finally:
        if cleanup_parent:
            try:
                staging_parent.rmdir()
            except OSError:
                pass


def plan_meshes(addon, objects, lod_levels, include_switches, target=None):
    plan = (addon.plan_switch_export(objects, include_switches=include_switches, target=target)
            if objects else dict(objects=[], sources=[], hidden=set(), groups=[], bindings={}))
    if target is not None:
        if plan['hidden']:
            names = ', '.join(sorted(obj.name for obj in plan['hidden']))
            raise ValueError('动画 Mod 包含已关闭渲染的网格：' + names)
        target_plan = addon.plan_switch_export([target], include_switches=False)
        if lod_levels:
            target_plan = addon.expand_lod_plan(target_plan, lod_levels)
        return plan, [(obj, plan['objects']) for obj in target_plan['objects']]
    if lod_levels is None:
        lod_levels = addon.lod_levels_for_export(objects, all_levels=True)
    if lod_levels:
        plan = addon.expand_lod_plan(plan, lod_levels)
    return plan, [(group[0], group) for group in plan['sources']]


def published_mesh_reuse(staging, destination, previous, mod_id, templates):
    """Reuse typed output only for verified identical native inputs and file identity."""
    available = _PUBLISHED_MESH_INPUTS.get(destination, {})
    records = {}
    templates_by_target = {(t['path'], t['asset']): (t['sha256'], t['cab'], t['pathId'])
                           for t in templates if t['kind'] == 'Mesh'}

    def reuse(row):
        path = row['path']
        # Exact field and editable snapshot hashes also cover weight-only and
        # shape-only edits. Template identity covers source re-extraction.
        digest = hashlib.sha256()
        for data in (row['authorData'], *[row['fieldData'][k] for k in sorted(row['fieldData'])]):
            digest.update(struct.pack('<Q', len(data)))
            digest.update(data)
        signature = (mod_id, row['partId'], row['meshId'], row['material'],
                     row['targetPath'], row['targetAsset'], row['vertices'], row['indices'],
                     tuple(row['bonePaths']), tuple(row['shapeNames']),
                     templates_by_target[row['targetPath'], row['targetAsset']], digest.digest())
        records[path] = signature
        if previous is None or previous.get(row['meshId'], 'path', fallback='') != path:
            return False
        current = destination / path
        if not current.is_file():
            return False
        stat = current.stat()
        if available.get(path) != (signature, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns):
            return False
        target = staging / path
        target.parent.mkdir(parents=True, exist_ok=True)
        _prepare_publication_file(current, target)
        return True

    return reuse, records


def remember_published_meshes(destination, records, partial):
    available = dict(_PUBLISHED_MESH_INPUTS.get(destination, {})) if partial else {}
    for path, signature in records.items():
        resource = destination / path
        if resource.is_file():
            stat = resource.stat()
            available[path] = (signature, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    _PUBLISHED_MESH_INPUTS.pop(destination, None)
    _PUBLISHED_MESH_INPUTS[destination] = available
    while len(_PUBLISHED_MESH_INPUTS) > 8:
        del _PUBLISHED_MESH_INPUTS[next(iter(_PUBLISHED_MESH_INPUTS))]


def rebuild_physics_update(header, destination, source, evidence, rig, edited, document,
                           addon, physics, physics_document, changes):
    for section in header.sections():
        row = header[section]
        if row.get('type') != 'physics':
            continue
        snapshot = format_io.read_format3_physics_resource(
            destination / row['path'], section, include_native=True)
        layout = physics.read_resource_layout(snapshot['native'])
        if layout['identity'] != document['id']:
            continue
        records = addon.skeleton_author_nodes(rig)
        if row.get('skeleton') or addon.encode_skeleton(rig, records=records) != snapshot['skeleton']:
            raise ValueError(f'{rig.name} 的物理骨架已变化。请选齐关联资源后完整导出。')
        previous = physics_document.decode(snapshot['document'])
        selected = {group['id']: group for group in document['groups']}
        prior_groups = {group['id']: group for group in previous['groups']}
        for identity, group in selected.items():
            if identity not in prior_groups or group['nodes'] != prior_groups[identity]['nodes']:
                name = next(obj.name for obj in edited if obj.eiem_physics.identity == identity)
                raise ValueError(f'{name} 的物理链或骨骼绑定已变化。请选齐关联网格后完整导出。')
        colliders = {row['id']: row for row in previous['colliders']}
        colliders.update((row['id'], row) for row in document['colliders'])
        prior_groups.update(selected)
        used = {collider for group in prior_groups.values() for collider in group['colliders']}
        previous['groups'] = list(prior_groups.values())
        previous['colliders'] = [colliders[key] for key in sorted(used)]
        targets = {key: value['targets'] for key, value in layout['groups'].items()}
        native = physics.build_resource(source, evidence, previous, records, targets)
        author_data = format_io.encode_format3_physics_snapshot(
            physics_document.encode(previous), snapshot['skeleton'])
        changes[section] = row['path'], native, author_data, snapshot['targets']
        return
    raise ValueError(f'{rig.name} 的物理组在目标 Mod 中找不到。请选齐关联网格后完整导出。')


def export_native_package(addon, destination, mesh_objects, *, armatures=None,
                          physics_objects=None, lod_levels=None,
                          include_switches=True, source_baseline='', effect_roots=None,
                          animation_mod=None, active_groups=(), mesh_plan=None, partial=False,
                          animation_ids=None):
    started = time.perf_counter()
    cache = {'__frozen_files__': {}}
    try:
        objects = list(mesh_objects)
        target = animation_mod.target if animation_mod else None
        primary = baseline_for([target] if target else objects, source_baseline, physics_objects or ())
        packages = {primary}
        packages.update(Path(slot.material.get('eiem_author_package')).resolve()
                        for obj in objects for slot in obj.material_slots
                        if slot.material and slot.material.get('eiem_author_package'))
        packages.update(Path(option.material.get('eiem_author_package')).resolve()
                        for obj in objects for group in getattr(obj, 'eiem_material_switches', ())
                        for option in getattr(group, 'options', ())
                        if option.material and option.material.get('eiem_author_package'))
        if effect_roots is None and addon is not None:
            effect_roots = addon.effect_editor.export_roots((), objects, addon)
        modules, dll = pack_modules()
        # AnimeStudio acquires the same mutex in its own process. Finish native
        # effect builds before taking the source locks for package publication.
        phase = time.perf_counter()
        effect_builds = addon.effect_editor.build_attachments(
            effect_roots or (), primary, owners=map(addon.mesh_export_template, objects))
        effect_build_ms = (time.perf_counter() - phase) * 1000
        packages.update(Path(request.portable_payload['source']).resolve()
                        for _,_,request in effect_builds)
        with contextlib.ExitStack() as locks:
            for package in sorted(packages, key=lambda p: str(p).casefold()):
                locks.enter_context(modules['author_source'].source_read_lock(package))
            return _export_native_package(
                addon, destination, objects, modules=modules, dll=dll,
                source_package=primary, armatures=armatures,
                physics_objects=physics_objects, lod_levels=lod_levels,
                include_switches=include_switches, source_baseline=source_baseline,
                resource_cache=cache, effect_builds=effect_builds, animation_mod=animation_mod,
                active_groups=active_groups, mesh_plan=mesh_plan, partial=partial,
                started=started, effect_build_ms=effect_build_ms, animation_ids=animation_ids)
    finally:
        for stream, _signature, _result in cache['__frozen_files__'].values():
            stream.close()


def _export_native_package(addon, destination, mesh_objects, *, modules, dll,
                          source_package, effect_builds, started, effect_build_ms, armatures=None,
                          physics_objects=None, lod_levels=None,
                          include_switches=True, source_baseline='', resource_cache=None,
                          animation_mod=None, active_groups=(), mesh_plan=None, partial=False,
                          animation_ids=None):
    import bpy
    detail = dict(meshSnapshot=0., materialTexture=0., meshEncoding=0., effect=effect_build_ms, effectAuthor=0., writeAuthor=0.)
    snapshot_hits = snapshot_misses = 0
    exported_physics = exported_skeletons = 0
    physics_resources = []
    if bpy.context.mode != 'OBJECT': raise ValueError('请回到物体模式后导出')
    objects = list(mesh_objects)
    physics_objects = [obj for obj in physics_objects or () if not obj.eiem_physics.mesh_cloth]
    if not objects and animation_mod is None and not (partial and physics_objects):
        raise ValueError('Format 3 导出需要至少一个 EFF Mesh')
    source = modules['author_source'].AuthorSource(source_package,
                modules['author_source'].AuthorCore(dll))
    destination = Path(destination).resolve()
    resource_cache = resource_cache if resource_cache is not None else {}
    header = None
    previous_text = ''
    if (destination/'mod.ini').is_file():
        previous_text = (destination/'mod.ini').read_text(encoding='utf-8-sig')
        header = read_export_ini(previous_text)
        if header.get('Mod', 'format', fallback='') != '3':
            raise ValueError('Blender 只读取或覆盖 Format 3 Mod；请先使用 Mod Manager 迁移旧格式。')
        if header.get('Mod', 'type', fallback='') == 'effect':
            raise ValueError('不能用角色资源覆盖独立特效 Mod；请为角色选择新的输出目录。')
    if partial and (header is None or header.get('Mod', 'controls', fallback='ini') != 'ini' or
                    header.get('Mod', 'script_version', fallback='') not in (str(LATEST_INI_SCRIPT_VERSION), '3')):
        raise ValueError('更新需要已按当前 INI 格式导出的角色 Mod。请选择原目录，或先完整导出一次。')
    mod_id = header['Mod']['id'] if partial else token(destination.name)
    resource_history, published_ids = export_resource_ids(bpy.context.scene, destination, header if partial else None)
    existing_paths = export_update.published_layout(destination, header, published_ids) if partial else None
    previous_parts = {section.split('_switch_', 1)[0] for section in header or ()
                      if section.startswith('Part')}
    previous_parts.update('Part' + section.removeprefix('Mesh_Part').split('_switch_', 1)[0]
                          for section in published_ids if section.startswith('Mesh_Part'))
    previous_parts.update(section.split('_switch_', 1)[0]
                          for section in published_ids if section.startswith('Part'))
    if destination == source.package or source.package in destination.parents:
        raise ValueError('不能覆盖原生来源目录')
    preserved_controls = None if animation_mod else preserved_controls_for_objects(objects)
    program_source = control_program_source(preserved_controls)
    rule_bindings = list((preserved_controls or {}).get('program_rule_bindings', {}).values())
    program_materials = control_program_materials(program_source) | {
        binding['material'] for binding in rule_bindings if binding['target'].startswith('material.')}
    program_bindings = control_program_bindings(program_source) + rule_bindings
    bpy.context.view_layer.update()
    target_object = animation_mod.target if animation_mod else None
    plan, target_groups = mesh_plan if mesh_plan is not None else plan_meshes(
        addon, objects, lod_levels, include_switches, target_object)
    geometry_update = partial and animation_mod is None and not effect_builds
    if geometry_update:
        program_source = ''
    changed_physics = {}
    originals = {addon.mesh_export_template(view) for view in plan['objects']
                 if view not in plan['hidden']}
    part_owners = imported_part_owners(originals, bpy.data.collections)
    material_switch_by_object_slot = {}
    material_switch_definitions = []
    seen_material_switches = set()
    for original in sorted(originals, key=lambda obj: obj.name_full):
        claimed_slots = set()
        for group in original.eiem_material_switches:
            definition = addon.material_switch_definition(group)
            if definition['identity'] in seen_material_switches:
                raise ValueError('材质切换组 ID 重复，请重新创建该组')
            if definition['slot'] in claimed_slots:
                raise ValueError(original.name + ' 的同一材质槽不能配置多个切换组')
            if definition['slot'] >= len(original.material_slots):
                raise ValueError(original.name + ' 缺少材质切换目标槽')
            seen_material_switches.add(definition['identity'])
            claimed_slots.add(definition['slot'])
            definition['variable'] = '$material_' + definition['identity']
            material_switch_definitions.append(definition)
            material_switch_by_object_slot[(original.as_pointer(), definition['slot'])] = definition
    encode = modules['type_tree'].encode
    # Image sections are package-local.  Restrict lookup to the source package
    # being exported so a second imported Mod with the same section/path
    # cannot silently supply the first Mod's pixels.
    source_packages = {str(source.package).replace('\\', '/').casefold()}
    source_packages.update(
        str(o.get('eiem_author_package', '')).replace('\\', '/').casefold()
        for o in objects if o.get('eiem_author_package'))
    source_packages.update(
        str(slot.material.get('eiem_author_package', '')).replace('\\', '/').casefold()
        for obj in plan['objects'] for slot in addon.mesh_export_template(obj).material_slots
        if slot.material and slot.material.get('eiem_author_package'))
    source_packages.update(
        str(material.get('eiem_author_package', '')).replace('\\', '/').casefold()
        for switch in material_switch_definitions for material in switch['options']
        if material.get('eiem_author_package'))
    images = addon.ExportImages()
    primary_owner = str(source.package).replace('\\', '/').casefold()
    for image in bpy.data.images:
        section = str(image.get('eiem_section', ''))
        owner = str(image.get('eiem_author_package', '')).replace('\\', '/').casefold()
        if not section or (owner and owner not in source_packages):
            continue
        if section in images and owner != primary_owner:
            continue
        images[section] = image
    selected_materials = set()
    for original in originals:
        for slot in {polygon.material_index for polygon in original.data.polygons}:
            switch = material_switch_by_object_slot.get((original.as_pointer(), slot))
            if switch:
                selected_materials.update(addon.material_switch_export_options(switch,include_switches))
            elif slot < len(original.material_slots) and original.material_slots[slot].material:
                selected_materials.add(original.material_slots[slot].material)
    material_sections = material_ids(selected_materials)
    parts, materials, textures, rules = [], {}, {}, []
    exported_parameters = {}
    texture_inputs = {}
    texture_cache = {}
    material_sources = {}
    resolved_material_records = {}
    resolved_materials = validate_export_material_sources(
        source, selected_materials, material_sources, records=resolved_material_records)
    snapshots, part_cache, snapshot_rigs = {}, {}, {}
    skin_cache = {}
    from . import eiem_shortcut_ui
    switch_defs = eiem_shortcut_ui.add_operation_groups(bpy.context.scene, plan['groups'], active_groups)
    switches = [addon.controls.switch_record(row) for row in switch_defs]
    shortcut_actions = (eiem_shortcut_ui.export_actions(
                        bpy.context.scene, switch_defs, active_groups, animation_ids=animation_ids,
                        effect_ids={root['eff_effect_id'] for root, _, _ in effect_builds}
                        if animation_ids is not None else None)
                        if include_switches and not geometry_update else ())
    linked_materials = {row[3] for row in shortcut_actions if row[2] == 'cycle'}
    if include_switches:
        switches.extend(dict(variable=row['variable'], label=row['label'],
                             key='' if row['identity'] in linked_materials else row['key'],
                             stateCount=len(row['options']), stateValues=list(range(len(row['options']))),
                             default=row['default']) for row in material_switch_definitions)
    if animation_mod and animation_mod.additive and animation_mod.visibility_key and include_switches:
        switches.append(dict(variable='$show_animation_models', label='显示追加模型',
                             key=animation_mod.visibility_key, stateCount=2,
                             default=0))
    armatures={next((modifier.object for modifier in original.modifiers
                     if modifier.type=='ARMATURE' and modifier.object),None)
               for original in originals}
    armatures.discard(None)
    from . import eiem_effect_mounts
    mount_roots=[root for root,_,_ in effect_builds]
    skeleton_records_by_rig={}
    rest_records = {}
    for rig in sorted(armatures, key=lambda obj: obj.name_full):
        has_animation=any(clip.enabled and (animation_ids is None or clip.identity in animation_ids)
                          for clip in rig.eiem_bone_animations)
        records=rest_records[rig]=addon.skeleton_author_nodes(rig)
        has_author_bones=any(not source_node for _bone,_record,source_node in records)
        if animation_mod or has_animation or has_author_bones:
            skeleton_records_by_rig[rig]=records
    if animation_mod:
        game_rig = target_object.find_armature()
        skeleton_records_by_rig[game_rig] = [
            row for row in addon.skeleton_author_nodes(game_rig) if row[2]]
        # Author siblings can precede native siblings in Blender bone order.
        native_indices = {bone.name: i for i, (bone, _, _) in
                          enumerate(skeleton_records_by_rig[game_rig])}
        skeleton_records_by_rig[game_rig] = [
            (bone, (record[0], native_indices[bone.parent.name] if bone.parent else -1,
                    *record[2:]), True)
            for bone, record, _ in skeleton_records_by_rig[game_rig]]
    preserved_rig_ids = {}
    for rig in skeleton_records_by_rig:
        section = rig.get('eiem_skeleton_section', '')
        if not section and rig.get('eiem_author_package') and rig.get('eiem_import_id'):
            package = Path(rig['eiem_author_package'])
            if _is_format3_mod(package):
                section = rig.get('eiem_section', '')
        if section.startswith('Skeleton') and len(section) > len('Skeleton'):
            preserved_rig_ids[rig.name_full] = section.removeprefix('Skeleton')
    format3 = modules['author_format3']
    skeleton_ids = format3.named_resource_ids(
        [(rig.name_full, rig.name_full) for rig in skeleton_records_by_rig], 'Rig')
    skeleton_ids = format3._retain_resource_ids(skeleton_ids, preserved_rig_ids, preserved_rig_ids.values())
    if len(set(skeleton_ids.values())) != len(skeleton_ids):
        raise ValueError('所选骨架包含重复的已发布 Skeleton 标识。请分别导出这些 Mod。')
    skeleton_id_by_rig = {rig: skeleton_ids[rig.name_full] for rig in skeleton_records_by_rig}
    skeletons=[];bone_animations=[];retargets_by_rig={}
    companion_physics_rigs = {}
    for rig,records in skeleton_records_by_rig.items():
        skeleton_id=skeleton_id_by_rig[rig]
        nodes=[record for _,record,_ in records]
        source_nodes=[source for _,_,source in records]
        if animation_mod and rig != game_rig:
            nodes = animation_mod.independent_rest(rig, game_rig, records, addon)
            source_nodes = [False] * len(nodes)
            # An empty path identifies the assembly mount. The named bones
            # below it belong to the independent rig.
            source_nodes[0] = not nodes[0][0]
        retargets = {} if animation_mod else addon.skeleton_retargets(rig, records)
        retargets_by_rig[rig] = retargets
        skeleton_data = addon.bone_animation.encode_skeleton(nodes, source_nodes=source_nodes)
        skeletons.append(dict(id=skeleton_id, label=rig.name_full,
                              retargets=retargets, data=skeleton_data))
        if animation_mod and rig != game_rig:
            placed_nodes = addon.bone_animation.decode_skeleton(skeleton_data)['nodes']
            companion_physics_rigs[rig] = (
                skeleton_id,
                [(bone, node, source_node)
                 for (bone, _, _), node, source_node in zip(records, placed_nodes, source_nodes)])
        if not geometry_update and not animation_mod and any(
                clip.enabled and (animation_ids is None or clip.identity in animation_ids)
                for clip in rig.eiem_bone_animations):
            bone_animations.extend(addon.shape_animation.export_bone_clips(
                rig,addon,skeleton_id,include_switches,animation_ids=animation_ids))
    if animation_mod:
        bone_animations, clips_by_object, controls_by_object = animation_mod.compile(
            addon, originals, game_rig, skeleton_records_by_rig, skeleton_id_by_rig,
            include_switches, source_meshes=animation_mod.source_meshes, animation_ids=animation_ids)
    else:
        clips_by_object = {} if geometry_update else {
            original.as_pointer(): addon.shape_animation.export_clips(
                original, addon, include_switches, clips=None if animation_ids is None else
                [clip for clip in original.data.eiem_shape_animations if clip.identity in animation_ids])
            for original in originals}
        controls_by_object = {}
        if not geometry_update:
            addon.plan_shape_controls(list(originals), include_hotkeys=include_switches)
            controls_by_object = {original.as_pointer(): shape_controls(addon, original, include_switches)
                                  for original in originals}
    camera_animations = []
    audio_tracks = []
    if not geometry_update:
        exported_groups = ({row['_groupIdentity'] for row in bone_animations if row.get('_groupIdentity')}
                           | {row['_groupIdentity'] for rows in clips_by_object.values()
                              for row in rows if row.get('_groupIdentity')})
        if animation_ids is not None:
            exported_groups |= set(animation_ids)
        anchor_rig = game_rig if animation_mod else next(iter(skeleton_records_by_rig), None)
        camera_objects = []
        for scene_obj in sorted(bpy.context.scene.objects, key=lambda o: o.name_full):
            if scene_obj.type != 'CAMERA' or not getattr(scene_obj, 'eiem_bone_animations', ()):
                continue
            selected_cam = scene_obj.select_get()
            cam_ids = [clip.identity for clip in scene_obj.eiem_bone_animations
                       if clip.enabled and (clip.identity in exported_groups or
                                            (selected_cam and (animation_ids is None or clip.identity in animation_ids)))]
            if cam_ids:
                camera_objects.append(scene_obj)
                camera_animations.extend(addon.shape_animation.export_camera_clips(
                    scene_obj, addon, include_switches, anchor_rig=anchor_rig, animation_ids=set(cam_ids)))
                exported_groups.update(cam_ids)
        audio_sources = [*skeleton_records_by_rig.keys(), *camera_objects]
        if audio_sources:
            audio_tracks = addon.shape_animation.collect_audio_tracks(
                audio_sources, include_switches, animation_ids=animation_ids,
                exported_groups=exported_groups if exported_groups else None)
    with _export_temporary_directory(resource_cache, destination,
                                      prefix='eff-native-export-') as temporary:
        staging = Path(temporary)/'mod'
        staging.mkdir()
        resource_cache['__trusted_roots__'] = (staging.resolve(),)
        for obj, group in target_groups:
            path, asset, level = addon.lod.mesh_export_target(obj)
            target = source.resolve('Mesh', path, asset)
            members = []
            for view in group:
                if view in plan['hidden']: continue
                original = addon.mesh_export_template(view)
                identity = original.as_pointer()
                if identity not in snapshots:
                    phase = time.perf_counter()
                    if animation_mod and animation_mod.additive:
                        snapshots[identity] = addon.write_mesh(None, original, return_snapshot=True,
                                                              skin_cache=skin_cache, independent=True)
                        hit = False
                    else:
                        snapshots[identity], hit = _cached_mesh_snapshot(addon, original, skin_cache)
                    detail['meshSnapshot'] += (time.perf_counter()-phase)*1000
                    snapshot_hits += int(hit);snapshot_misses += int(not hit)
                    snapshot_rigs[identity] = next((modifier.object for modifier in original.modifiers
                                                   if modifier.type == 'ARMATURE' and modifier.object), None)
                if identity not in part_cache:
                    cache = []
                    phase = time.perf_counter()
                    splits = _snapshot_parts(snapshots[identity], addon.format_io.encode_mesh)
                    detail['meshEncoding'] += (time.perf_counter()-phase)*1000
                    for slot, author, author_data in splits:
                        mat = original.material_slots[slot].material if slot < len(original.material_slots) else None
                        if mat is None: raise ValueError(original.name+' 缺少材质槽 '+str(slot))
                        switch = material_switch_by_object_slot.get((identity, slot))
                        variants = (addon.material_switch_export_options(switch,include_switches)
                                    if switch else [mat])
                        for variant in variants:
                            mid = material_sections[variant.as_pointer()]
                            if mid not in materials:
                                phase = time.perf_counter()
                                material_animated = any(
                                    clip.enabled for clip,_track in
                                    addon.material_animation.action_tracks(variant, animation_ids=animation_ids))
                                parameters = list(addon.material_editor.parameter_specs(variant))
                                try:
                                    record = collect_material(
                                        addon, resolved_materials[variant.as_pointer()], variant,
                                        images, textures, temporary, encode, mid=mid,
                                        texture_cache=texture_cache,
                                        include_native_fields=False, texture_inputs=texture_inputs,
                                        force=bool(animation_mod or switch or material_animated or
                                                   parameters or mid in program_materials))
                                except (OSError, ValueError, KeyError) as error:
                                    raise ValueError(f'{original.name} / {variant.name} · {error}') from error
                                if record is not None:
                                    materials[mid] = record
                                    if parameters and not geometry_update:
                                        exported_parameters[mid] = parameters
                                detail['materialTexture'] += (time.perf_counter()-phase)*1000
                        phase = time.perf_counter()
                        fields = native_mesh_fields(modules, source, target, author,
                                                    snapshots[identity], slot, asset, encode)
                        detail['meshEncoding'] += (time.perf_counter()-phase)*1000
                        pid = mesh_part_id(original.name, slot, len(splits),
                                           imported_part_id(original, part_owners), previous_parts)
                        controls = part_shape_controls(controls_by_object.get(identity, []),
                            modules['author_format3'].part_resource_id(pid), program_bindings)
                        common = dict(object=pid,vertices=author['vertex_count'],
                                      indices=len(author['indices']),bonePaths=author['bone_paths'],
                                      shapeNames=[c[0] for c in author['blend_channels']],shapeControls=controls,
                                      shapeOwner=str(original.data.get('eiem_control_id', '')),
                                      shapeAnimations=clips_by_object.get(identity, []),
                                      afterimage=original.eiem_afterimage,
                                      nativeTypeHash=target['native']['typeHash'],fieldData=fields)
                        rig=snapshot_rigs[identity]
                        if rig in skeleton_id_by_rig:common['skeleton']=skeleton_id_by_rig[rig]
                        bindings = list(plan['bindings'].get(view,[]))
                        if animation_mod and animation_mod.additive:
                            common.update(additive=True, gameSkeleton=skeleton_id_by_rig[game_rig])
                            if include_switches and animation_mod.visibility_key:
                                bindings.append(dict(variable='$show_animation_models', visible=[1]))
                        if switch and include_switches:
                            for option_index, variant in enumerate(variants):
                                variant_id = pid + '_switch_' + switch['identity'] + '_' + str(option_index)
                                mid = material_sections[variant.as_pointer()]
                                matched_slot = (
                                    _source_renderer_material_slot(
                                        source, target, resolved_material_records.get(variant.as_pointer()))
                                    if len(splits) > 1 else None
                                )
                                part = dict(common,partId=variant_id,
                                    authorData=author_data,
                                    visibilityBindings=bindings+[dict(variable=switch['variable'],visible=[option_index])],
                                    materialSlot=original.get('eiem_material_slot', inherited_source_material_slot(slot, matched_slot)))
                                if preserved_controls:
                                    control_mesh_id = str(original.get('eiem_controls_mesh_id', original.name))
                                    expressions = preserved_controls['visibility'].get(control_mesh_id, {})
                                    expression = expressions.get('%d|%s' % (
                                        slot, variant.get('eiem_section', '')))
                                    if expression is None:
                                        expression = expressions.get('%d|' % slot)
                                    if expression is not None:
                                        part['visibilityExpression'] = expression
                                if mid in materials:part['material']=mid
                                apply_part_material_scope(part, original, original.eiem_material_scope)
                                parts.append(part)
                                cache.append(variant_id)
                        else:
                            selected_material=variants[0] if switch else mat
                            mid=material_sections[selected_material.as_pointer()]
                            matched_slot = (
                                _source_renderer_material_slot(
                                    source, target, resolved_material_records.get(selected_material.as_pointer()))
                                if len(splits) > 1 else None
                            )
                            part=dict(common,partId=pid,
                                      authorData=author_data,
                                      visibilityBindings=bindings,
                                      materialSlot=original.get('eiem_material_slot', inherited_source_material_slot(slot, matched_slot)))
                            if preserved_controls:
                                control_mesh_id = str(original.get('eiem_controls_mesh_id', original.name))
                                expressions = preserved_controls['visibility'].get(control_mesh_id, {})
                                expression = expressions.get('%d|%s' % (
                                    slot, selected_material.get('eiem_section', '')))
                                if expression is None:
                                    expression = expressions.get('%d|' % slot)
                                if expression is not None:
                                    part['visibilityExpression'] = expression
                            if mid in materials:part['material']=mid
                            apply_part_material_scope(part, original, original.eiem_material_scope)
                            parts.append(part)
                            cache.append(pid)
                    part_cache[identity]=cache
                members.extend(part_cache[identity])
            key = tuple(members) if members else ('hidden', tuple(addon.mesh_export_template(v).as_pointer() for v in group))
            existing = next((r for r in rules if r['_key']==key),None)
            if existing:
                existing['targets'].append(dict(level=level,sourcePath=path,sourceAsset=asset))
            else:
                rules.append(dict(_key=key,sourcePath=path,sourceAsset=asset,hidden=not members and not animation_mod,parts=members,
                                  targets=[dict(level=level,sourcePath=path,sourceAsset=asset)]))
        if animation_mod:
            # Each exact target has its own channel mapping. Keep the regular
            # replacement/companion parts associated with the same target.
            shape_routes = {}
            for obj in animation_mod.source_meshes:
                tracks = clips_by_object.get(obj.as_pointer(), ())
                if not tracks:
                    continue
                channels = {name for track in tracks for name in track['channels']}
                controls = [dict(row, variable='', hotkey_increase='', hotkey_decrease='')
                            for row in controls_by_object[obj.as_pointer()] if row['shape'] in channels]
                part_id = 'AnimationShape_' + mesh_part_id(obj.name_full, 0, 1)
                source_plan = addon.plan_switch_export([obj], include_switches=False) if obj.data.get('eiem_section') else None
                if source_plan and lod_levels:
                    source_plan = addon.expand_lod_plan(source_plan, lod_levels)
                views = source_plan['objects'] if source_plan else [obj]
                for view in views:
                    path, asset, _ = addon.lod.mesh_export_target(view)
                    source.resolve('Mesh', path, asset)
                    if (path, asset) in shape_routes and shape_routes[path, asset] != part_id:
                        raise ValueError('同一游戏 Mesh 有多份形态动作：' + asset)
                    shape_routes[path, asset] = part_id
                parts.append(dict(partId=part_id, object=part_id, additive=True,
                                  animationOnly=True, gameSkeleton=skeleton_id_by_rig[game_rig],
                                  shapeAnimations=tracks, shapeControls=controls))
            source_targets = {(t['sourcePath'], t['sourceAsset']): rule['parts']
                              for rule in rules for t in rule['targets']}
            if not objects and any(identity not in shape_routes for identity in source_targets):
                part_id = 'AnimationTarget'
                parts.append(dict(partId=part_id, object=part_id, additive=True,
                                  animationOnly=True, gameSkeleton=skeleton_id_by_rig[game_rig]))
                for identity in source_targets.keys() - shape_routes.keys():
                    shape_routes[identity] = part_id
            if shape_routes:
                grouped = {}
                for (path, asset) in sorted(source_targets.keys() | shape_routes.keys()):
                    members = list(source_targets.get((path, asset), ()))
                    if (path, asset) in shape_routes:
                        members.append(shape_routes[path, asset])
                    grouped.setdefault(tuple(members), []).append(dict(sourcePath=path,sourceAsset=asset))
                rules = [dict(hidden=False, parts=list(members), targets=[
                    dict(target, level=index) for index, target in enumerate(targets)])
                    for members, targets in grouped.items()]
        # Hide rules across LODs group by the exact original author's family.
        material_clips=[];seen_materials=set()
        for mat in sorted(() if geometry_update else selected_materials,
                          key=lambda material:material_sections[material.as_pointer()]):
            if mat and mat.as_pointer() not in seen_materials and mat.as_pointer() in material_sections:
                seen_materials.add(mat.as_pointer());material_clips.extend(addon.material_animation.export_clips(
                    mat,material_sections[mat.as_pointer()],addon,include_switches,animation_ids=animation_ids))
        phase = time.perf_counter()
        effects=addon.effect_editor.export_attachments(
            objects,part_cache,addon,effect_builds,source.package,animation_ids=animation_ids)
        if not include_switches:
            for effect in effects:
                effect['keys'] = []
        detail['effect'] += (time.perf_counter()-phase)*1000
        for rule in rules:
            base=min(rule['targets'],key=lambda t:t['level'])
            rule['sourcePath'],rule['sourceAsset']=base['sourcePath'],base['sourceAsset']
            base['level']=0
        # Mesh weights determine which authored Physics chains belong in the
        # package; exporting them with the full author directory keeps the
        # dependency graph in one transaction.
        used_by_rig = {}
        for identity, snapshot in snapshots.items():
            rig = snapshot_rigs[identity]
            if rig is not None and not geometry_update:
                used_by_rig.setdefault(rig, set()).update(_snapshot_used_bones(snapshot))
        bone_tables = {}
        physics_candidates = () if geometry_update or animation_ids is not None else (
            bpy.context.scene.objects if animation_mod else bpy.data.objects)
        for group in physics_candidates:
            if (group.eiem_physics.kind != 'GROUP' or group.eiem_physics.mesh_cloth or
                    group in physics_objects):
                continue
            rig = group.eiem_physics.rig
            if rig not in used_by_rig or (animation_mod and rig not in companion_physics_rigs):
                continue
            if rig not in bone_tables:
                author = sys.modules[addon.__package__ + '.eiem_physics_authoring']
                bone_tables[rig] = author.bones(rig, rest_records.get(rig))
            table = bone_tables[rig]
            paths = {table[node.bone_id][1][0] for node in group.eiem_physics.nodes
                     if node.role == 'MOVE' and node.bone_id in table}
            if paths & used_by_rig[rig]:
                physics_objects.append(group)
            elif paths:
                print(f"[EFF] 提示：物理组 '{group.name}' 的运动骨骼无导出网格权重且未被显式选中，已跳过导出。")
        if physics_objects:
            from importlib import import_module
            physics = import_module(modules['author_source'].__package__ + '.physics')
            author = sys.modules[addon.__package__ + '.eiem_physics_authoring']
            physics_document = sys.modules[addon.__package__ + '.eiem_physics_document']
            native_source = sys.modules[addon.__package__ + '.eiem_physics_source']
            evidence = native_source.read_evidence(source.package / 'physics/components.json')
            rigs = {obj.eiem_physics.rig for obj in physics_objects}
            for rig in rigs:
                groups = [obj for obj in physics_objects if obj.eiem_physics.rig == rig]
                if rig not in rest_records:
                    rest_records[rig] = addon.skeleton_author_nodes(rig)
                document = author.author_document(groups, 'shared.skeleton', records=rest_records[rig])
                resource_id = 'ResourcePhysics' + document['id']
                if partial:
                    rebuild_physics_update(header, destination, source, evidence, rig, groups,
                                           document, addon, physics, physics_document, changed_physics)
                    exported_physics += len(groups)
                    continue
                for group in document['groups']:
                    for node in group['nodes']:
                        if node['role'] == 'MOVE' and node['bone'] in retargets_by_rig.get(rig, {}):
                            raise ValueError('同一骨骼不能同时由重定向和物理组驱动：' + node['bone'])
                exported_physics += len(groups); exported_skeletons += 1
                if rig in companion_physics_rigs:
                    animation_skeleton, skeleton = companion_physics_rigs[rig]
                else:
                    animation_skeleton = ''
                    skeleton = rest_records[rig]
                skeleton_bytes = addon.encode_skeleton(rig, records=skeleton)
                mesh_bones = {identity: _snapshot_used_bones(snapshot)
                              for identity, snapshot in snapshots.items() if snapshot_rigs[identity] == rig}
                published_parts = {
                    identity: [modules['author_format3'].part_resource_id(part_id)
                               for part_id in part_ids]
                    for identity, part_ids in part_cache.items()}
                published_rules = [dict(rule, parts=[
                    modules['author_format3'].part_resource_id(part_id)
                    for part_id in rule['parts']]) for rule in rules]
                targets = {group['id']: physics.group_mesh_targets(
                    group, mesh_bones, published_rules, published_parts) for group in document['groups']}
                document['skeleton'] = 'skeletons/physics_' + document['id'] + '.skeleton'
                data = _physics_payload(source, physics, evidence, document, skeleton, targets)
                author_data = addon.format_io.encode_format3_physics_snapshot(
                    physics_document.encode(document), skeleton_bytes)
                physics_resources.append(dict(
                    id=resource_id,
                    label=rig.name_full,
                    native=data,
                    author=author_data,
                    skeleton=animation_skeleton,
                    targets=sorted({target for rows in targets.values() for target in rows})))
        author_done = time.perf_counter()
        started_format3 = time.perf_counter()
        phase = time.perf_counter()
        from . import eiem_effect_author_resources
        for root, attachment in zip(mount_roots, effects):
            if attachment['id'] != root['eff_effect_id']:
                continue
            owner = root.eff_effect.owner
            rig = addon.effect_editor.preview.mount_rig(owner) if owner else None
            if rig is not None and not (attachment.get('part') and rig in skeleton_id_by_rig and
                                        (not animation_mod or rig == game_rig)):
                attachment['mountSkeleton'] = base64.b64encode(
                    addon.encode_skeleton(rig, records=rest_records.get(rig))).decode('ascii')
        author_files = eiem_effect_author_resources.encode_author_snapshots(effects, modules['author_format3'].identifier)
        eiem_effect_mounts.collect_animation_tracks(mount_roots,effects,include_switches)
        detail['effectAuthor'] = (time.perf_counter() - phase) * 1000
        source_packages = {source.package: source}
        source_packages.update((baseline.package, baseline)
                               for baseline in material_sources.values())
        reused_dds = (export_update.reuse_published_dds(destination, header, materials, textures, published_ids)
                      if partial else set())
        templates = modules['author_format3'].resolve_templates(
            source_packages.values(), rules, include_texture=bool(textures))
        format3_staging = Path(temporary) / 'format3'
        format3_staging.mkdir()
        phase = time.perf_counter()
        format3 = modules['author_format3']
        records, native_textures = format3_native_records(format3, source, parts, textures.values(), rules)
        mesh_ids, writer_rows, reused_meshes, part_aliases = plan_mesh_resources(
            parts, records, header if partial else None, destination, published_ids)
        published_ids.update(part_aliases)
        # Explicit Mesh choices already use their published IDs on updates.
        chosen_mesh_ids = set(mesh_ids.values())
        writer_ids = {key: value for key, value in published_ids.items()
                      if key not in chosen_mesh_ids}
        if partial:
            writer_ids.update((mesh_id, mesh_id) for mesh_id in chosen_mesh_ids if mesh_id in header)
            writer_ids.update((texture_id, texture_id) for texture_id in reused_dds)
        removed_sample_rules = set()
        output_program = program_source
        if not partial and preserved_controls and preserved_controls['material_sample_rules']:
            sample_channels = {track['variable'] for clip in material_clips for track in clip['targets']}
            removed_sample_rules = {name for name, variable in preserved_controls['material_sample_rules'].items()
                                    if variable not in sample_channels}
            if removed_sample_rules:
                output_program = '\n'.join(raw for name, raw in _ini_sections(program_source).items()
                                           if name not in removed_sample_rules)
        effect_resources = eiem_effect_author_resources.merge_resource_sets(effects,
            existing=dict(materials=materials, textures=list(textures.values())),
            occupied=mesh_ids.values()) if effects else None
        tool = shared_resources.native_tool_file('eff_author_assets.dll')
        written = modules['author_format3'].write_format3_directory(
            format3_staging, mod_id, parts, materials,
            list(textures.values()), rules, switches, material_clips, effects,
            physics=physics_resources, author_files=author_files, extra_resources=effect_resources,
            target_bundles=modules['author_format3'].resolve_target_bundles(
                source_packages.values(), rules),
            skeletons=skeletons,bone_animations=bone_animations,animation_library=tool,
            camera_animations=camera_animations,audio_tracks=audio_tracks,
            state_defaults=(preserved_controls['defaults'] if preserved_controls else None),
            persistent_states=(preserved_controls['persistent'] if preserved_controls else None),
            preserved_controls=(preserved_controls['controls'] if preserved_controls else None),
            preserved_bindings=(preserved_controls['bindings'] if preserved_controls else None),
            key_switch_enabled=(preserved_controls['key_switch_enabled'] if preserved_controls else True),
            control_program_source=material_parameter_program(output_program, exported_parameters, rule_bindings),
            shortcut_actions=shortcut_actions,
            script_version=3 if (camera_animations or audio_tracks) else LATEST_INI_SCRIPT_VERSION,
            existing_paths=existing_paths, published_ids=writer_ids, part_mesh_ids=mesh_ids,
            reserved_ids=header.sections() if partial else (),
            existing_effects=export_update.effect_layout(destination, header, format_io) if partial and effects else None,
            texture_template=next((t for t in templates if t['kind'] == 'Texture2D'), None))
        locations = written['_resourceLocations']
        native_meshes = [
            dict(row, path=locations[mesh_id]['path'], partId=written['_partIds'][row['partId']])
            for mesh_id, row in writer_rows]
        for mesh_id, source_path in reused_meshes.items():
            path = format3_staging / locations[mesh_id]['path']
            path.parent.mkdir(parents=True, exist_ok=True)
            _prepare_publication_file(source_path, path)
        eiem_effect_author_resources.finalize_author_resources(format3_staging,effects,written)
        detail['writeAuthor'] = (time.perf_counter() - phase) * 1000
        reuse, input_records = published_mesh_reuse(
            format3_staging, destination, header, mod_id, templates)
        try:
            writer_report = write_format3_native_assets(
                tool, mod_id, templates, native_meshes,
                native_textures, format3_staging, reuse=reuse)
        except (OSError, ValueError) as error:
            raise ValueError('Format 3 native author writer could not complete: ' + str(error)) from error
        scene = bpy.context.scene
        control_baseline = (scene.get('eiem_export_control_baseline', '{}') if geometry_update else
                            merge_export_controls(format3_staging, destination, scene,
                                                  header, program_source, partial=partial,
                                                  removed_sample_rules=removed_sample_rules))
        if partial:
            for section, (filename, data, author_data, targets) in changed_physics.items():
                path = format3_staging / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(modules['author_format3'].encode_physics_resource(
                    section, filename, data, author_data, targets))
                with (format3_staging / 'mod.ini').open('a', encoding='utf-8') as stream:
                    stream.write('\n' + _ini_sections(previous_text)[section])
            export_update.merge(format3_staging, destination, previous_text,
                                modules['author_format3'], sys.modules[__name__],
                                changed_physics=changed_physics, preserve_controls=geometry_update,
                                resource_ids=published_ids, reused_dds=reused_dds)
        manifest = modules['author_format3'].read_format3_directory(format3_staging, tool)
        format3_done = time.perf_counter()
        source.assert_current()
        for material_baseline in material_sources.values():
            material_baseline.assert_current()

        def publication_reader(path):
            path = Path(path)
            if (path / 'mod.ini').is_file():
                header = configparser.ConfigParser(interpolation=None, delimiters=('=',), strict=True)
                header.optionxform = str
                with (path / 'mod.ini').open(encoding='utf-8-sig') as stream:
                    header.read_file(stream)
                if header.get('Mod', 'format', fallback='') != '3':
                    raise ValueError('Format 3 发布目标包含其他格式 Mod')
            return modules['author_format3'].read_format3_directory(path, tool)

        if partial and (destination/'mod.ini').read_text(encoding='utf-8-sig') != previous_text:
            raise ValueError('导出期间目标 mod.ini 已修改。请重新检查后再更新。')
        changes = {}
        package = publish(format3_staging, destination, publication_reader,
                          candidate=manifest, changes=changes)
        remember_published_meshes(destination, input_records, partial)
        remember_export_resource_ids(bpy.context.scene, destination, mod_id, resource_history, published_ids, written)
        bpy.context.scene['eiem_export_control_baseline'] = control_baseline
        if not geometry_update:
            try:
                saved_history = json.loads(control_baseline)
                if isinstance(saved_history, dict) and str(destination) in saved_history:
                    _write_disk_control_baseline(destination, saved_history[str(destination)])
            except (ValueError, TypeError):
                pass
        _prune_texture_compression_cache()
        publish_done = time.perf_counter()
        return dict(meshes=len(writer_rows) + len(reused_meshes), materials=len(materials),
                    textures=sum(name.casefold().endswith('.dds') for name in package['_files']),
                    textureBindings=len(textures),
                    skeletons=exported_skeletons, physics=exported_physics, format=3,
                    rules=len(rules), nativeSubmission=True,
                    exportSeconds=time.perf_counter()-started,
                    effects=len(effects or []), exportDetailMs=detail,
                    meshSnapshotHits=snapshot_hits, meshSnapshotMisses=snapshot_misses,
                    exportCostsMs=dict(author=(author_done-started)*1000,
                        format3=(format3_done-started_format3)*1000,
                        publish=(publish_done-format3_done)*1000),
                    format3Writer=writer_report, publicationChanges=changes,
                    format3Files=len(package['_files']),
                    authorPhysicsGroups=sorted(group.name for group in physics_objects),
                    authorAnimations=addon.shape_animation.exported_group_labels(
                        bone_animations, material_clips,
                        *(part.get('shapeAnimations', ()) for part in parts),
                        *(effect.get('_mount_tracks', ()) for effect in effects)))
