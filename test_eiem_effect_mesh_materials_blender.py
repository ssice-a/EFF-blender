"""Background Blender regression. Run with --factory-startup --python this_file -- ADDON."""
import copy
import importlib
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import patch
import zipfile

package = Path(sys.argv[sys.argv.index('--') + 1]).resolve()
sys.path.insert(0, str(package.parent))


def module(name):
    return importlib.import_module(package.name + '.' + name)


assets = module('eiem_effect_assets')
doc = module('eiem_effect_document')
fmt = module('eiem_format')
codec = module('nativepack.type_tree')
scene = module('eiem_effect_scene_material')
bridge = module('eiem_effect_material')


def cache_test(folder):
    schema = 'schemas/' + 'd' * 64 + '.json'
    spec = dict(identity='cab:23', state='parsed', classId=23, data='data/23.json', schema=schema)
    files = {'effect.json': json.dumps(dict(format='EFF_EFFECT_SOURCE', version=1, objects=[spec])).encode(),
             'source/manifest.json': b'{}', schema: b'{"nodes":[]}', spec['data']: b'{"m_Materials":[]}'}
    hashes = {key: doc.digest(data) for key, data in files.items()}
    files['source/generated-files.json'] = json.dumps(dict(format='EFF_GENERATED_FILES/1', files=hashes)).encode()
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    cache = folder / ('x' * 85) / ('y' * 85)
    source = fmt.materialize_effect_source(stream.getvalue(), cache)
    path = fmt._win_io_path(source / schema)
    assert len(str(source / schema)) > 260
    assert doc.load_source(source)['source'] == str(source)
    path.write_bytes(b'{}')
    try:
        doc.load_source(source)
    except ValueError as error:
        assert schema in str(error)
    else:
        raise AssertionError('missing integrity check')
    assert fmt.materialize_effect_source(stream.getvalue(), cache) == source
    assert doc.load_source(source)['schemas'][schema] == {'nodes': []}
    assert not list(cache.glob('.t-*'))
    print('PASS long path, receipt mismatch and re-extraction', len(str(source / schema)))
    return source


class Node(dict):
    type = 'EMPTY'


def pointer(pid):
    return dict(m_FileID=0, m_PathID=pid)


def export_test(source):
    def n(kind, name, level):
        return dict(type=kind, name=name, level=level, metaFlag=0, byteSize=-1, version=1)
    nodes = [n('Material', 'Base', 0), n('Saved', 'm_SavedProperties', 1),
             n('vector', 'm_TexEnvs', 2), n('Array', 'Array', 3), n('int', 'size', 4),
             n('pair', 'data', 4), n('string', 'first', 5), n('Array', 'Array', 6),
             n('int', 'size', 7), n('char', 'data', 7), n('Env', 'second', 5),
             n('PPtr<Texture>', 'm_Texture', 6), n('int', 'm_FileID', 7), n('SInt64', 'm_PathID', 7)]
    schema = codec.Schema.compile(nodes)
    values = {'cab:21': dict(m_SavedProperties=dict(m_TexEnvs=[
        dict(first='_MainTex', second=dict(m_Texture=pointer(28)))])), 'cab:28': {}}
    objects = [dict(identity='cab:' + str(k), classId=k, references=[], schema='s',
                    native=dict(cab='cab', pathId=k)) for k in (21, 28, 23, 137, 199, 999)]
    ids = ['cab:23', 'cab:137', 'cab:199']
    for identity in ids:
        values[identity] = dict(m_Materials=[pointer(21)], m_RenderMode=0)
    values['cab:137'].update(m_Bones=[pointer(0)], m_Mesh=pointer(43))
    renderer = [n('Renderer', 'Base', 0), n('vector', 'm_Materials', 1),
                n('Array', 'Array', 2), n('int', 'size', 3), n('PPtr<Material>', 'data', 3),
                n('int', 'm_FileID', 4), n('SInt64', 'm_PathID', 4)]
    for item in objects:
        if item['identity'] in ids:
            item['schema'] = 'r'
    state = dict(format='EFF_EFFECT_WORKSPACE', version=1,
                 catalog=dict(objects=objects, hierarchy=[dict(identity=ids[0], components=ids)]),
                 schemas={'s': dict(nodes=nodes), 'r': dict(nodes=renderer)}, source=str(source), values=values,
                 hashes=dict.fromkeys(values, 'A' * 64), original=copy.deepcopy(values),
                 sourceEffectSha256='B' * 64, sourceManifestSha256='C' * 64)
    edit = doc.Editor(state)
    root = Node(eff_effect_id='test', eff_effect_components=json.dumps(ids + ['cab:999']))
    root.eff_effect = NS(all_lods=True)
    mat = Node(eff_effect_resource=True, eff_effect_components='["cab:21"]')
    mat.eff_effect_textures = [NS(name='_MainTex', image=NS(is_dirty=True))]
    root.children_recursive = [mat, Node(eff_preview=True, eff_effect_components=json.dumps(ids))]
    assert [i for _, i in assets._material_renderers(root, edit)] == ids
    for i in ids[:2]:
        assert edit.editable(i, ['m_Materials', 0]) and not edit.editable(i, ['m_Bones'])
    values['cab:137']['m_Bones'] = []
    try:
        edit.export()
    except ValueError:
        pass
    else:
        raise AssertionError('read-only bones changed')
    values['cab:137']['m_Bones'] = [pointer(0)]

    class Texture(dict):
        def set(self, key, data):
            self[key] = NS(data=data)

    texture = Texture(m_ColorSpace=NS(data=1), m_Name=NS(data='source'), m_TextureFormat=NS(data=17))

    # Substitute only native template reads, texture pixels and origin metadata.
    # Material encoding, PPtr allocation, re-decoding and reachability run as shipped.
    def tree(native, identity):
        native.rows['cab'] = dict(objects=[o['native'] for o in objects])
        return (NS(schema=schema) if identity == 'cab:21' else texture), b'original'

    with (patch.object(assets.NativeAssets, 'tree', tree),
          patch.object(assets, 'texture_tree', return_value=codec.from_data(schema, values['cab:21'])),
          patch.object(bridge, 'image', return_value=None),
          patch.object(scene, 'material_for_origin', return_value={})):
        result = assets.export_document(root, edit)
    clones = {row['template']: int(row['identity'].split(':')[1]) for row in result['assets']}
    assert len(result['assets']) == 2 and set(clones) == {'cab:21', 'cab:28'}
    rows = {row['identity']: row['data'] for row in result['objects']}
    assert set(rows) == set(ids)
    assert all(row['m_Materials'] == [pointer(clones['cab:21'])] for row in rows.values())
    assert rows['cab:137']['m_Bones'] == [pointer(0)] and rows['cab:137']['m_Mesh'] == pointer(43)
    assert values == state['original']
    playback = module('eiem_effect_playback')
    editor = module('eiem_effect_editor')
    crc = playback.timeline.crc('_TintColor') & 0xfffffff
    bindings = [dict(customType=22, path=1, typeID=23, attribute=crc | (n << 28)) for n in (4, 5, 6)]
    clip = NS(name='decal', bindings=bindings)
    clips = NS(paths={1: [dict(name='ring', components=ids)]}, clips={'cab:74': clip})
    values['cab:21']['m_SavedProperties']['m_Colors'] = [dict(first='_TintColor', second={})]
    hits = playback.animated_material_properties(edit, clips)
    assert len(hits) == 1 and hits[0]['components'] == ['r', 'g', 'b'] and hits[0]['renderer'] == 'cab:23'
    messages = []
    editor._warn_material_animation(NS(report=lambda kind, text: messages.append(text)), edit, hits)
    assert len(messages) == 1 and '_TintColor' in messages[0] and 'ring' in messages[0]
    values['cab:23']['m_Materials'] = [pointer(0)]
    assert not playback.animated_material_properties(edit, clips)
    print('PASS material clip warning, channel grouping and detached material')
    print('PASS mixed static, skinned, particle renderers, shared texture clone and immutable bones')


with TemporaryDirectory() as tmp:
    import shutil
    try:
        export_test(cache_test(Path(tmp)))
    finally:
        shutil.rmtree(fmt._win_io_path(Path(tmp), recursive=True))
