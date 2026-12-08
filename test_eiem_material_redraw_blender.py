"""Run with Blender --background --factory-startup --python-exit-code 1."""
import argparse
import importlib.util
import statistics
import sys
import time
from pathlib import Path

import bpy


parser = argparse.ArgumentParser()
parser.add_argument('--package-root', type=Path, default=Path(__file__).parent)
args = parser.parse_args(sys.argv[sys.argv.index('--') + 1:] if '--' in sys.argv else [])
spec = importlib.util.spec_from_file_location(
    'EFFMaterialRedrawTest', args.package_root / '__init__.py',
    submodule_search_locations=[str(args.package_root)])
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)
package.register()
editor = package.eiem_blender_addon.material_editor


class MaterialPanelSettings(bpy.types.PropertyGroup):
    brightness: bpy.props.FloatProperty()


bpy.utils.register_class(MaterialPanelSettings)
bpy.types.Material.test_panel_settings = bpy.props.PointerProperty(type=MaterialPanelSettings)
bpy.types.Material.test_later_panel_settings = bpy.props.PointerProperty(type=MaterialPanelSettings)
material = bpy.data.materials.new('Large animated material')


def path_cost(property_name='test_panel_settings'):
    settings = getattr(material, property_name)
    samples = []
    for _ in range(3):
        start = time.perf_counter()
        for _ in range(24):
            assert settings.path_from_id('brightness') == property_name + '.brightness'
        samples.append((time.perf_counter() - start) / 24)
    return statistics.median(samples)


class Layout:
    def __init__(self):
        self.fields = []

    def row(self, **kwargs):
        return self

    box = split = row

    def label(self, **kwargs):
        pass

    def prop(self, owner, name, **kwargs):
        if isinstance(owner, editor.EFF_PG_material_value):
            self.fields.append(owner.key)

    def operator(self, *args, **kwargs):
        return argparse.Namespace()


try:
    material['eiem_shader'] = 'HGRP/CharacterNPR_VFX'
    for index in range(550):
        key = f'eiem_float._Test{index}'
        material[key] = '0.75'
        row = material.eiem_editor_values.add()
        row.name = row.key = key
    material.test_panel_settings.brightness = 2
    # Old projects can have editor rows stored before other panels' settings.
    material.eiem_editor_values[422].keyframe_insert(data_path='scalar', frame=1)
    expected = [dict(row.items()) for row in material.eiem_editor_values]
    before = path_cost()
    editor._prepare_material(material)
    after = path_cost()
    assert [dict(row.items()) for row in material.eiem_editor_values][:len(expected)] == expected
    animation = package.eiem_blender_addon.material_animation
    track, = animation.discover_action_tracks(material)
    assert track['property'] == '_Test422'
    assert track['curves'][0].evaluate(1) == .75
    # The animation continues to address the same row by its original index.
    assert material.path_resolve('eiem_editor_values[422].scalar') == .75
    assert after <= before / 8, (round(before * 1000, 3), round(after * 1000, 3))
    material.test_later_panel_settings.brightness = 3
    before_late = path_cost('test_later_panel_settings')
    assert not editor._controls_ready(material)
    editor._prepare_pending()
    assert editor._controls_ready(material)
    assert path_cost('test_later_panel_settings') <= before_late / 8
    assert material.path_resolve('eiem_editor_values[422].scalar') == .75

    material.eiem_editor_advanced = True
    material.eiem_editor_search = '_Test'
    seen = set()
    pages = (len(expected) + editor._RAW_SEARCH_PAGE_SIZE - 1) // editor._RAW_SEARCH_PAGE_SIZE
    for page in range(pages):
        assert bpy.ops.eiem.material_search_page(material_name=material.name, page=page) == {'FINISHED'}
        layout = Layout()
        editor.draw(layout, material)
        fields = {key for key in layout.fields if key.startswith('eiem_float._Test')}
        assert 0 < len(fields) <= editor._RAW_SEARCH_PAGE_SIZE, (
            page, len(fields), material.get(editor._ROW_ORDER_KEY), editor._row_order(material))
        assert not seen.intersection(fields)
        seen.update(fields)
    assert seen == {row['key'] for row in expected}
    material.eiem_editor_search = '_Test422'
    assert material.eiem_editor_search_page == 0
    layout = Layout()
    editor.draw(layout, material)
    assert layout.fields == ['eiem_float._Test422']
    print(f'PASS material RNA path lookup: {before * 1000:.3f} ms -> {after * 1000:.3f} ms', flush=True)
finally:
    bpy.data.materials.remove(material)
    del bpy.types.Material.test_later_panel_settings
    del bpy.types.Material.test_panel_settings
    bpy.utils.unregister_class(MaterialPanelSettings)
    package.unregister()
