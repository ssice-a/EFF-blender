"""Author compiler contracts: exact Mesh scope and new topology isolation."""
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.nativepack import physics
from tools.nativepack.type_tree import Schema, from_data, decode, encode
from tools.nativepack.resource_file import encode_resource, decode_resource


def schema(kind, name, children=()):
    return Schema(kind, name, False, list(children))


def array(name, element):
    return schema('vector', name, [schema('Array', 'Array', [schema('int', 'size'), element])])


def ref(name):
    return schema('PPtr<Object>', name, [schema('int', 'm_FileID'), schema('SInt64', 'm_PathID')])


class PhysicsCompilerTests(unittest.TestCase):
    def test_existing_resource_layout_keeps_targets_and_topology(self):
        writer = physics.Writer()
        writer.text(physics.STRUCTURE); writer.text('rig-id')
        writer.n(1); writer.text('root'); writer.text(''); writer.n(1); writer.n(0)
        writer.numbers((0, 0, 0, 0, 0, 0, 1, 1, 1, 1))
        writer.n(0); writer.n(1)
        writer.text('collider-id'); writer.text('sphere'); writer.text('root'); writer.text('CAB-1')
        writer.n(456); writer.numbers((0, 0, 0, 0, 0, 0, 1))
        writer.n(1); writer.text('group-id'); writer.text('tail'); writer.text('CAB-1')
        writer.n(123); writer.n(1); writer.text('assets/coat'); writer.text('Coat_LOD0')
        writer.n(2); writer.text('root/fixed'); writer.n(0)
        writer.text('root/fixed/tail'); writer.n(1)
        writer.n(1); writer.text('collider-id')
        layout = physics.read_resource_layout(bytes(writer.data))
        self.assertEqual(layout['identity'], 'rig-id')
        self.assertEqual(layout['skeleton'], [('root', '', True, False, (0, 0, 0, 0, 0, 0, 1, 1, 1, 1))])
        self.assertEqual(layout['groups']['group-id']['targets'], [('assets/coat', 'Coat_LOD0')])
        self.assertEqual(layout['groups']['group-id']['nodes'], [('root/fixed', False), ('root/fixed/tail', True)])
        with self.assertRaisesRegex(ValueError, 'unreferenced'):
            physics.read_resource_layout(bytes(writer.data) + b'\0')

    def test_mesh_scope_tracks_weighted_parts_and_all_declared_lods(self):
        group = {'name': 'tail', 'nodes': [{'bone': 'root/fixed', 'role': 'FIXED'},
                                         {'bone': 'root/fixed/tail', 'role': 'MOVE'}]}
        used = {10: {'root/fixed/tail'}, 20: {'root/fixed'}, 30: {'other'}}
        parts = {10: ['tail-blue', 'tail-red'], 20: ['body'], 30: ['other']}
        rules = [{'parts': ['tail-blue', 'tail-red'], 'targets': [
                    {'sourcePath': 'assets/tail0', 'sourceAsset': 'Tail0'},
                    {'sourcePath': 'assets/tail1', 'sourceAsset': 'Tail1'}]},
                 {'parts': ['body'], 'targets': [{'sourcePath': 'assets/body', 'sourceAsset': 'Body'}]},
                 {'parts': ['other'], 'targets': [{'sourcePath': 'assets/other', 'sourceAsset': 'Other'}]}]
        self.assertEqual(physics.group_mesh_targets(group, used, rules, parts),
                         [('assets/tail0', 'Tail0'), ('assets/tail1', 'Tail1')])
        with self.assertRaisesRegex(ValueError, 'no selected weighted Mesh'):
            physics.group_mesh_targets(group, {20: used[20]}, rules, parts)

    def test_new_cloth_does_not_inherit_donor_topology_or_references(self):
        ptr = {'m_FileID': 3, 'm_PathID': 999}
        curve = schema('Curve', 'damping', [array('m_Curve', schema('Key', 'data', [schema('float', 'value')]))])
        max_distance = schema('Curve', 'maxDistance', [schema('float', 'value'), schema('bool', 'useCurve'),
            schema('AnimationCurve', 'curve', [array('m_Curve', schema('Key', 'data', [schema('float', 'value')]))])])
        data = schema('Cloth', 'serializeData', [schema('int', 'clothType'), schema('int', 'connectionMode'),
                schema('int', 'paintMode'), schema('int', 'meshWriteMode'),
                schema('ReductionSettings', 'reductionSetting', [schema('float', 'shapeDistance')]),
                schema('MotionConstraint', 'motionConstraint', [schema('bool', 'useMaxDistance'), max_distance]),
                array('sourceRenderers', ref('data')), array('paintMaps', ref('data')),
                array('rootBones', ref('data')), array('ignoreFromRootBones', ref('data')),
                schema('Collision', 'colliderCollisionConstraint', [array('colliderList', ref('data'))]), curve])
        built = schema('Data2', 'serializeData2', [schema('Prebuild', 'preBuildData', [
                schema('bool', 'enabled'), array('transformArray', ref('data'))])])
        template_schema = schema('MonoBehaviour', 'Base', [ref('m_GameObject'), schema('bool', 'm_Enabled'),
                ref('m_Script'), schema('string', 'm_Name'), data, built])
        original = from_data(template_schema, dict(m_GameObject=ptr, m_Enabled=1, m_Script=ptr, m_Name='donor',
                serializeData=dict(clothType=1, connectionMode=4, paintMode=1, meshWriteMode=1,
                    reductionSetting={'shapeDistance': 0.0},
                    motionConstraint={'useMaxDistance': 0, 'maxDistance': {
                        'value': .3, 'useCurve': 0, 'curve': {'m_Curve': [{'value': 1.0}, {'value': 1.0}]}}},
                    sourceRenderers=[ptr], paintMaps=[ptr],
                    rootBones=[ptr], ignoreFromRootBones=[ptr], colliderCollisionConstraint={'colliderList': [ptr]},
                    damping={'m_Curve': [{'value': 5.0}]}),
                serializeData2={'preBuildData': {'enabled': 1, 'transformArray': [ptr]}}))
        saved = encode(original)
        result = physics.cloth_template(decode(template_schema, saved), {'name': 'new-tail', 'nativeParameters': [
                  {'path': 'serializeData.damping.m_Curve.0.value', 'floating': True, 'value': .2},
                  {'path': 'serializeData.damping.m_Curve.1.value', 'floating': True, 'value': .8}]})
        self.assertEqual(encode(original), saved)
        self.assertEqual(result['m_Script'].plain(), ptr)
        self.assertEqual(result['m_GameObject'].plain(), {'m_FileID': 0, 'm_PathID': 0})
        self.assertEqual(result['serializeData']['rootBones'].items(), [])
        self.assertEqual(result['serializeData2']['preBuildData']['transformArray'].items(), [])
        self.assertEqual(result['serializeData2']['preBuildData']['enabled'].data, 0)
        self.assertEqual(result['serializeData']['connectionMode'].data, 0)
        self.assertEqual([key['value'].data for key in result['serializeData']['damping']['m_Curve'].items()], [.2, .8])
        self.assertEqual(encode(decode(template_schema, encode(result))), encode(result))
        self.assertEqual(decode(template_schema, encode(result))['serializeData']['connectionMode'].data, 0)
        surface = physics.cloth_template(original, {'name': 'new-cloth', 'nativeParameters': [
            {'path': 'serializeData.connectionMode', 'floating': False, 'value': 3}]})
        self.assertEqual(surface['serializeData']['clothType'].data, 1)
        self.assertEqual(decode(template_schema, encode(surface))['serializeData']['connectionMode'].data, 3)

    def test_ignore_role_preserved_in_resource_layout(self):
        writer = physics.Writer()
        writer.text(physics.STRUCTURE); writer.text('rig-ignore')
        writer.n(0); writer.n(0); writer.n(0)
        writer.n(1); writer.text('grp-1'); writer.text('skirt'); writer.text('CAB-1')
        writer.n(123); writer.n(1); writer.text('assets/skirt'); writer.text('Skirt_LOD0')
        writer.n(3)
        writer.text('root/fixed'); writer.n(physics.ROLE_CODE['FIXED'])
        writer.text('root/fixed/move'); writer.n(physics.ROLE_CODE['MOVE'])
        writer.text('root/fixed/ignore_branch'); writer.n(physics.ROLE_CODE['IGNORE'])
        writer.n(0)
        layout = physics.read_resource_layout(bytes(writer.data))
        self.assertEqual(
            layout['groups']['grp-1']['nodes'],
            [('root/fixed', False), ('root/fixed/move', True), ('root/fixed/ignore_branch', 'IGNORE')],
        )
        # Reject duplicate bone path (even with different roles) and zero-MOVE groups.
        dup_writer = physics.Writer()
        dup_writer.text(physics.STRUCTURE); dup_writer.text('rig-dup')
        dup_writer.n(0); dup_writer.n(0); dup_writer.n(0)
        dup_writer.n(1); dup_writer.text('grp-dup'); dup_writer.text('skirt'); dup_writer.text('CAB-1')
        dup_writer.n(123); dup_writer.n(1); dup_writer.text('assets/skirt'); dup_writer.text('Skirt_LOD0')
        dup_writer.n(2)
        dup_writer.text('root/b'); dup_writer.n(physics.ROLE_CODE['FIXED'])
        dup_writer.text('root/b'); dup_writer.n(physics.ROLE_CODE['MOVE'])
        dup_writer.n(0)
        with self.assertRaises(ValueError):
            physics.read_resource_layout(bytes(dup_writer.data))
        nomove_writer = physics.Writer()
        nomove_writer.text(physics.STRUCTURE); nomove_writer.text('rig-nomove')
        nomove_writer.n(0); nomove_writer.n(0); nomove_writer.n(0)
        nomove_writer.n(1); nomove_writer.text('grp-nm'); nomove_writer.text('skirt'); nomove_writer.text('CAB-1')
        nomove_writer.n(123); nomove_writer.n(1); nomove_writer.text('assets/skirt'); nomove_writer.text('Skirt_LOD0')
        nomove_writer.n(2)
        nomove_writer.text('root/a'); nomove_writer.n(physics.ROLE_CODE['FIXED'])
        nomove_writer.text('root/b'); nomove_writer.n(physics.ROLE_CODE['IGNORE'])
        nomove_writer.n(0)
        with self.assertRaises(ValueError):
            physics.read_resource_layout(bytes(nomove_writer.data))

    def test_sphere_collider_synthesizes_zero_span_capsule_when_no_sphere_donor(self):
        ptr = {'m_FileID': 1, 'm_PathID': 77}
        vec3 = lambda name: schema('Vector3f', name, [schema('float', 'x'), schema('float', 'y'), schema('float', 'z')])
        cap_schema = schema('MonoBehaviour', 'Base', [
            ref('m_GameObject'), schema('bool', 'm_Enabled'), ref('m_Script'), schema('string', 'm_Name'),
            vec3('center'), vec3('size'),
            schema('int', 'direction'), schema('int', 'reverseDirection'),
            schema('int', 'radiusSeparation'), schema('int', 'alignedOnCenter'),
        ])
        donor_cap = from_data(cap_schema, dict(
            m_GameObject=ptr, m_Enabled=1, m_Script=ptr, m_Name='donor_cap',
            center={'x': 1.0, 'y': 2.0, 'z': 3.0}, size={'x': 0.05, 'y': 0.09, 'z': 0.40},
            direction=0, reverseDirection=1, radiusSeparation=1, alignedOnCenter=0,
        ))
        effective = {'name': 'SphereSynth', 'shape': 'CAPSULE', 'radius': 0.08,
                     'endRadius': 0.08, 'span': 0.0, 'alignedOnCenter': True}
        synth = physics.collider_template(donor_cap, effective)
        self.assertAlmostEqual(synth['size']['x'].data, 0.08, places=6)
        self.assertAlmostEqual(synth['size']['y'].data, 0.08, places=6)
        self.assertAlmostEqual(synth['size']['z'].data, 0.16, places=6)
        self.assertEqual(synth['radiusSeparation'].data, 0)
        self.assertEqual(synth['alignedOnCenter'].data, 1)


if __name__ == '__main__': unittest.main()
