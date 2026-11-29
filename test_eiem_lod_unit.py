import unittest

import eiem_lod


class Mesh:
    type = "MESH"

    def __init__(self, level):
        self.name = "BodyLOD%d" % level
        self.data = {
            "eiem_section": "MeshBodyLOD%d" % level,
            "eiem_asset": "BodyLOD%d" % level,
            "eiem_source": "assets/body_lod%d.fbx" % level,
            "eiem_target_asset": "BodyLOD%d" % level,
            "eiem_target_path": "assets/body_lod%d.fbx" % level,
        }
        self._values = {
            "eiem_render_asset": "BodyLOD%d" % level,
            "eiem_render_section": "RenderBodyLOD%d" % level,
            "eiem_author_package": "authoring/body",
        }

    def get(self, key, default=None):
        return self._values.get(key, default)

    def __getitem__(self, key):
        return self._values[key]

    def __contains__(self, key):
        return key in self._values


class LodTests(unittest.TestCase):
    def test_custom_mesh_keeps_its_resource_identity_when_attached_to_renderer_lod(self):
        render_lods = [Mesh(level) for level in range(4)]
        for level, render in enumerate(render_lods):
            render._values['eiem_render_asset'] = 'S_wpn_sword_0021_01_lod%d' % level
            render._values['eiem_render_section'] = 'RenderS_wpn_sword_0021_01_lod%d' % level
        custom = Mesh(5)
        custom.name = 'MeshS_wpn_sword_0021_01_lod005_13'
        custom._values['eiem_render_asset'] = 'S_wpn_sword_0021_01_lod3'
        custom._values['eiem_render_section'] = 'RenderS_wpn_sword_0021_01_lod3'
        custom.data['eiem_section'] = custom.name
        custom.data['eiem_source'] = 'assets/effects/s_fx_endminf_wep.fbx'
        custom.data['eiem_target_path'] = 'assets/effects/s_fx_endminf_wep.fbx'
        custom.data['eiem_target_asset'] = 'S_wpn_sword_0021_01_lod005'
        self.assertEqual(eiem_lod.mesh_lod_level(custom), 3)
        candidates = render_lods + [custom]
        self.assertEqual(eiem_lod.discover_mesh_lods(custom, candidates), {3})

        plan = dict(objects=[custom], groups=[], bindings={}, hidden=set())
        expanded = eiem_lod.expand_lod_plan(
            plan, [0, 1, 2, 3], candidates,
            lambda obj: (obj.data['eiem_target_path'], obj.data['eiem_target_asset']))

        self.assertEqual(expanded['objects'], [custom])
        self.assertEqual(custom.data['eiem_target_asset'], 'S_wpn_sword_0021_01_lod005')
        self.assertEqual(custom.data['eiem_target_path'],
                         'assets/effects/s_fx_endminf_wep.fbx')

    def test_render_section_wins_when_render_asset_names_an_independent_mesh_lod(self):
        custom = Mesh(5)
        custom.name = 'MeshS_wpn_sword_0021_01_lod005_13'
        custom._values['eiem_render_asset'] = 'S_wpn_sword_0021_01_lod005'
        custom._values['eiem_render_section'] = 'RenderS_wpn_sword_0021_01_lod3_14'
        custom.data['eiem_section'] = custom.name
        custom.data['eiem_source'] = 'assets/effects/s_fx_endminf_wep.fbx'
        custom.data['eiem_target_path'] = 'assets/effects/s_fx_endminf_wep.fbx'
        custom.data['eiem_target_asset'] = 'S_wpn_sword_0021_01_lod005'

        self.assertEqual(eiem_lod.mesh_lod_level(custom), 3)
        self.assertEqual(eiem_lod.discover_mesh_lods(custom, [custom]), {3})

    def test_export_rule_uses_render_lod_and_preserves_mesh_resource_identity(self):
        custom = Mesh(5)
        custom.name = 'MeshS_wpn_sword_0021_01_lod005_13'
        custom._values['eiem_render_asset'] = 'S_wpn_sword_0021_01_lod005'
        custom._values['eiem_render_section'] = 'RenderS_wpn_sword_0021_01_lod3_14'
        custom.data['eiem_section'] = custom.name
        custom.data['eiem_source'] = 'assets/effects/s_fx_endminf_wep.fbx'
        custom.data['eiem_target_path'] = 'assets/effects/s_fx_endminf_wep.fbx'
        custom.data['eiem_target_asset'] = 'S_wpn_sword_0021_01_lod005'

        self.assertEqual(eiem_lod.mesh_export_target(custom),
                         ('assets/effects/s_fx_endminf_wep.fbx',
                          'S_wpn_sword_0021_01_lod005', 3))

    def test_selected_lod0_prefers_same_mesh_source_over_independent_lod3_mesh(self):
        lod0 = Mesh(0)
        lod0._values['eiem_render_asset'] = 'S_wpn_sword_0021_01_lod0'
        lod0._values['eiem_render_section'] = 'RenderS_wpn_sword_0021_01_lod0'
        lod0.data['eiem_section'] = 'MeshS_wpn_sword_0021_01_lod0_0'
        lod0.data['eiem_asset'] = 'S_wpn_sword_0021_01_lod0'
        lod0.data['eiem_target_asset'] = 'S_wpn_sword_0021_01_lod0'
        lod0.data['eiem_source'] = 'assets/weapons/sword.fbx'
        lod0.data['eiem_target_path'] = 'assets/weapons/sword.fbx'

        lod3 = Mesh(3)
        lod3._values['eiem_render_asset'] = 'S_wpn_sword_0021_01_lod3'
        lod3._values['eiem_render_section'] = 'RenderS_wpn_sword_0021_01_lod3_9'
        lod3.data['eiem_section'] = 'MeshS_wpn_sword_0021_01_lod3_9'
        lod3.data['eiem_asset'] = 'S_wpn_sword_0021_01_lod3'
        lod3.data['eiem_target_asset'] = 'S_wpn_sword_0021_01_lod3'
        lod3.data['eiem_source'] = 'assets/weapons/sword.fbx'
        lod3.data['eiem_target_path'] = 'assets/weapons/sword.fbx'

        custom = Mesh(5)
        custom.name = 'MeshS_wpn_sword_0021_01_lod005_13'
        custom._values['eiem_render_asset'] = 'S_wpn_sword_0021_01_lod005'
        custom._values['eiem_render_section'] = 'RenderS_wpn_sword_0021_01_lod3_14'
        custom.data['eiem_section'] = custom.name
        custom.data['eiem_asset'] = 'S_wpn_sword_0021_01_lod005'
        custom.data['eiem_target_asset'] = 'S_wpn_sword_0021_01_lod005'
        custom.data['eiem_source'] = 'assets/effects/s_fx_endminf_wep.fbx'
        custom.data['eiem_target_path'] = 'assets/effects/s_fx_endminf_wep.fbx'

        plan = dict(objects=[lod0], groups=[], bindings={}, hidden=set())
        expanded = eiem_lod.expand_lod_plan(
            plan, [0, 3], [custom, lod0, lod3],
            lambda obj: (obj.data['eiem_target_path'], obj.data['eiem_target_asset']))
        lod3 = next(obj for obj in expanded['objects']
                    if eiem_lod.mesh_lod_level(obj) == 3)

        self.assertIs(eiem_lod.mesh_export_template(lod3), lod0)
        self.assertEqual(eiem_lod.mesh_export_target(lod3),
                         ('assets/weapons/sword.fbx',
                          'S_wpn_sword_0021_01_lod3', 3))

    def test_package_lods_use_selected_lod0_template(self):
        lod0 = Mesh(0)
        lod0._values['eiem_render_asset'] = 'S_actor_body_lod0'
        rows = [dict(type='Mesh', logicalPath='assets/body_lod0.asset', name='S_actor_body_lod0'),
                dict(type='Mesh', logicalPath='assets/body.fbx', name='S_actor_body_lod1'),
                dict(type='Material', logicalPath='assets/body.mat', name='S_actor_body_lod2')]
        candidates = [lod0] + eiem_lod.source_mesh_candidates('authoring/body', rows)
        self.assertEqual(eiem_lod.discover_mesh_lods(lod0, candidates), {0, 1})
        plan = dict(objects=[lod0], groups=[], bindings={lod0: ('$style', [0])}, hidden=set())
        expanded = eiem_lod.expand_lod_plan(plan, [0, 1, 2], candidates,
                                          lambda o: (o.data['eiem_target_path'], o.data['eiem_target_asset']))
        views = sorted(expanded['objects'], key=eiem_lod.mesh_lod_level)
        self.assertEqual(len(views), 2)
        self.assertIs(eiem_lod.mesh_export_template(views[1]), lod0)
        self.assertEqual(views[1].data['eiem_target_path'], 'assets/body.fbx')
        self.assertEqual(expanded['bindings'][views[1]], ('$style', [0]))

    def test_hidden_mesh_follows_prefab_lods_when_native_mesh_names_differ(self):
        base = Mesh(0)
        base._values.update(eiem_render_asset='Fur_lod0_20',
                            eiem_render_section='RenderFur_lod0_9')
        base.data.update(eiem_asset='Fur_lod0_20', eiem_target_asset='Fur_lod0_20',
                         eiem_source='assets/fur_lod0_20.asset',
                         eiem_target_path='assets/fur_lod0_20.asset')
        rows = [dict(type='Mesh', identity='fur0', logicalPath='assets/fur_lod0_20.asset',
                     name='Fur_lod0_20')]
        uses = [dict(ownerPath='Model/lod0/Fur_lod0', mesh=dict(identity='fur0'))]
        for level in range(1, 4):
            identity = 'fur%d' % level
            rows.append(dict(type='Mesh', identity=identity, logicalPath='assets/actor.fbx',
                             name='Fur_lod%d' % level))
            uses.append(dict(ownerPath='Model/lod%d/Fur_lod%d' % (level, level),
                             mesh=dict(identity=identity)))
        rows.append(dict(type='Mesh', identity='other', logicalPath='assets/other.fbx',
                         name='Fur_lod4_20'))
        uses.extend([
            dict(ownerPath='Other/lod0/Fur_lod0', mesh=dict(identity='fur0')),
            dict(ownerPath='Other/lod4/Fur_lod4', mesh=dict(identity='other')),
            dict(ownerPath='Shadow/lod1/FurShadow', mesh=dict(identity='fur1')),
        ])
        # Multiple consumers can use the same source mesh. The imported
        # renderer path identifies which branch is selected.
        base._values['eiem_render_path'] = 'Model/lod0/Fur_lod0'
        candidates = [base] + eiem_lod.source_mesh_candidates('authoring/body', rows, uses)
        plan = dict(objects=[base], groups=[], bindings={}, hidden={base})

        self.assertEqual(eiem_lod.lod_levels_for_export([base], candidates, all_levels=True),
                         [0, 1, 2, 3])
        expanded = eiem_lod.expand_lod_plan(plan, [0, 1, 2, 3, 4], candidates,
                                           eiem_lod.mesh_export_target)
        self.assertEqual({eiem_lod.mesh_export_target(o) for o in expanded['hidden']},
                         {('assets/fur_lod0_20.asset', 'Fur_lod0_20', 0),
                          ('assets/actor.fbx', 'Fur_lod1', 1),
                          ('assets/actor.fbx', 'Fur_lod2', 2),
                          ('assets/actor.fbx', 'Fur_lod3', 3)})
        self.assertEqual(set(expanded['objects']), expanded['hidden'])

        # Older imported scenes may only carry the Render section and exact
        # mesh target. A single native owner branch is enough in that case.
        del base._values['eiem_render_path']
        self.assertEqual(eiem_lod.discover_mesh_lods(base, candidates), {0})
        candidates = [base] + eiem_lod.source_mesh_candidates(
            'authoring/body', rows, [use for use in uses if not use['ownerPath'].startswith('Other/')])
        self.assertEqual(eiem_lod.discover_mesh_lods(base, candidates), {0, 1, 2, 3})

    def test_discovery_and_template_expansion(self):
        lod0, lod1 = Mesh(0), Mesh(1)
        candidates = [lod0, lod1]
        self.assertEqual(eiem_lod.discover_mesh_lods(lod0, candidates), {0, 1})

        plan = {
            "objects": [lod0],
            "groups": [],
            "bindings": {lod0: ("$style", [0])},
            "hidden": set(),
        }
        expanded = eiem_lod.expand_lod_plan(
            plan, [0, 1], candidates,
            lambda obj: ("source", obj.get("eiem_render_asset", "")),
        )
        self.assertEqual([eiem_lod.mesh_lod_level(obj)
                          for obj in expanded["objects"]], [0, 1])
        self.assertEqual(expanded["bindings"][expanded["objects"][1]],
                         ("$style", [0]))
        self.assertIs(eiem_lod.mesh_export_template(expanded["objects"][1]),
                      lod0)

    def test_missing_lod_is_not_invented(self):
        lod0 = Mesh(0)
        plan = {"objects": [lod0], "groups": [], "bindings": {}, "hidden": set()}
        with self.assertRaisesRegex(ValueError, "不存在"):
            eiem_lod.expand_lod_plan(
                plan, [4], [lod0], lambda obj: ("source", obj.name))

    def test_duplicate_object_order_is_shared_across_lods(self):
        original, duplicate, target = Mesh(0), Mesh(0), Mesh(1)
        original.name, duplicate.name = 'Sleeve', 'Sleeve.001'
        plan = dict(objects=[original, duplicate], groups=[], bindings={}, hidden=set())
        expanded = eiem_lod.expand_lod_plan(plan, [0, 1], [original, target],
                                          lambda o: ('source', o.get('eiem_render_asset')))
        self.assertEqual([[eiem_lod.mesh_export_template(o).name for o in group]
                          for group in expanded['sources']],
                         [['Sleeve', 'Sleeve.001'], ['Sleeve', 'Sleeve.001']])


if __name__ == "__main__":
    unittest.main()
