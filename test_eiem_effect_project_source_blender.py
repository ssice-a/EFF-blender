"""Import a real effect, reopen the blend after removing its source, and export."""
import importlib
import json
from pathlib import Path
import shutil
import sys
import tempfile

import bpy


addon_path, fixture, compiler = map(Path, sys.argv[sys.argv.index('--') + 1:])
sys.path.insert(0, str(addon_path.resolve().parent))
addon = importlib.import_module(addon_path.name)
addon.register()
fx = addon.eiem_blender_addon.effect_editor

with tempfile.TemporaryDirectory(prefix='EFF-project-effect-') as temporary:
    folder = Path(temporary)
    fx.project_source._cache_root = lambda: folder / 'sources'
    fx.effect_cache = lambda: str(folder / 'builds')
    source = shutil.copytree(fixture, folder / 'direct-import.efffx')
    root = fx.import_source(bpy.context, source)
    root.eff_effect.preview = False
    root.eff_effect.compiler = str(compiler.resolve())
    root.eff_effect.usage = fx.REPLACE_GAME_PREFAB
    baseline = fx.export_payload(fx.EffectSelection(root, None))
    extracted = Path(fx.editor(root).state['source'])
    assert extracted != source, 'import kept the unpack directory as its source'
    blend = folder / 'portable.blend'
    bpy.ops.wm.save_as_mainfile(filepath=str(blend))
    shutil.rmtree(source)
    shutil.rmtree(extracted)
    bpy.ops.wm.open_mainfile(filepath=str(blend))
    root = next(o for o in bpy.data.objects if o.get('eff_effect_document'))
    job = fx.ExportBatch([root], folder / 'mod')
    job.run()
    assert (folder / 'mod' / 'mod.ini').is_file()
    assert job.requests[0].portable_payload == baseline, 'reopening changed the exported author values'
    assert fx.effect_codec().read_native_build(job.requests[0].output)['particles'] > 0
    manifest = json.loads((extracted / 'source/manifest.json').read_bytes())
    native_file = extracted / manifest['serializedFiles'][0]['snapshot']['file']
    native_file.unlink()
    assert root.get(fx.project_source.SOURCE_KEY)
    assert fx.export_payload(fx.EffectSelection(root, None)) == baseline
    assert native_file.is_file(), 'export did not restore an individually removed native file'

addon.unregister()
print('PASS saved project exports after removal of the unpack directory and the extracted cache')
