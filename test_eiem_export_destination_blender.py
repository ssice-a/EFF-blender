"""Quick-update destinations must never override a later normal export dialog.

Run with --background --factory-startup --python-exit-code 1 --python THIS_FILE
     -- ADDON_DIRECTORY OUTPUT_DIRECTORY
"""
import importlib
import json
from pathlib import Path
import sys

import bpy


addon_dir, output = map(Path, sys.argv[sys.argv.index('--') + 1:])
sys.path.insert(0, str(addon_dir.resolve().parent))
package = importlib.import_module(addon_dir.name)
package.register()
addon = package.eiem_blender_addon
output = output.resolve()
output.mkdir(parents=True, exist_ok=True)
destinations = []
dialogs = []


real_execute = addon.EFF_OT_export.execute
invoke_in_background = False


def record_export(destination, **kwargs):
    destinations.append(Path(destination).resolve())
    clips = {'update-animation': 'Update animation'} if kwargs['partial'] else {}
    return dict(meshes=0, materials=0, textures=0, effects=1, exportSeconds=0,
                authorAnimations=clips)


def accept_dialog(operator, context, event):
    # Replace only the external file picker; execute the actual export callback
    # with the RNA values that the normal dialog would submit.
    dialogs.append(operator.package_directory)
    return real_execute(operator, context)


def dispatch(operator, context):
    # Blender bypasses invoke in background mode. Reach the same callback on
    # the actual registered operator without requiring another GPU window.
    if bpy.app.background and invoke_in_background:
        return addon.EFF_OT_export.invoke(operator, context, None)
    return real_execute(operator, context)


original = (addon.selected_export_resources, addon.ExportHelper.invoke, addon.export_package)
try:
    addon.selected_export_resources = lambda context=None, **_kwargs: ([], [], [], [])
    addon.ExportHelper.invoke = accept_dialog
    addon.export_package = record_export
    addon.EFF_OT_export.execute = dispatch
    internal = output / 'previous-quick-update'
    visible = output / 'chosen-parent'
    bpy.context.scene.eiem_export_mod_name = 'petals'
    assert bpy.ops.eiem.export_package('EXEC_DEFAULT', directory=str(visible),
        filepath=str(visible / 'ignored-filename'), package_directory=str(internal)) == {'FINISHED'}
    assert destinations[-1] == internal
    internal.mkdir(exist_ok=True)
    version = addon.native_export.LATEST_INI_SCRIPT_VERSION
    (internal / 'mod.ini').write_text(f'[Mod]\nformat=3\nid=internal\nscript_version={version}\nassembly_version=1\n', encoding='utf-8')
    bpy.context.scene.eiem_export_mod_name = 'renamed-for-next-export'
    assert bpy.ops.eiem.export_update('EXEC_DEFAULT') == {'FINISHED'}
    assert destinations[-1] == internal, 'quick update stopped reusing its exact destination'
    assert not bpy.context.scene.eiem_export_entries, 'quick update initialized the package list'
    # Reproduce already-remembered properties from an older add-on session.
    previous = bpy.context.window_manager.operator_properties_last('eiem.export_package')
    previous.package_directory = str(internal)
    bpy.context.scene.eiem_export_mod_name = 'petals'
    invoke_in_background = True
    # In a GUI Blender supplies remembered RNA values. Pass the legacy value
    # explicitly in background mode to exercise that exact callback state.
    inherited = dict(package_directory=previous.package_directory) if bpy.app.background else {}
    assert bpy.ops.eiem.export_package('INVOKE_DEFAULT', directory=str(visible),
        filepath=str(visible / 'ignored-filename'), **inherited) == {'FINISHED'}
    assert dialogs == [''], 'normal picker inherited the hidden quick-update destination'
    assert destinations[-1] == visible / 'petals', 'visible export choice was ignored'
    assert bpy.context.scene.eiem_export_last_directory == str(visible / 'petals')
    # Even an explicitly supplied override belongs only to EXEC_DEFAULT.
    assert bpy.ops.eiem.export_package('INVOKE_DEFAULT', directory=str(visible),
        package_directory=str(internal)) == {'FINISHED'}
    assert dialogs[-1] == '' and destinations[-1] == visible / 'petals'
    assert bpy.ops.eiem.export_package.get_rna_type().properties['package_directory'].is_skip_save
    # A blank name must be usable without editing an extra field.
    invoke_in_background = False
    bpy.context.scene.eiem_export_mod_name = ''
    assert bpy.ops.eiem.export_package('EXEC_DEFAULT', directory=str(visible)) == {'FINISHED'}
    assert destinations[-1].parent == visible
    assert destinations[-1].name and bpy.context.scene.eiem_export_mod_name == destinations[-1].name
    # Entering an existing package replaces that package, even with an old
    # remembered name. Do not create existing/old-name or existing/existing.
    existing = output / 'chosen-existing-mod'
    existing.mkdir(exist_ok=True)
    (existing / 'mod.ini').write_text('[Mod]\nformat=3\nid=existing\n', encoding='utf-8')
    # A filename remembered by ExportHelper is not a directory selection.
    # Reproduce choosing the Mods parent while a character Mod's name remains
    # in that field: it must not steal the explicitly named effect output.
    bpy.context.scene.eiem_export_mod_name = 'new-particles'
    assert bpy.ops.eiem.export_package('EXEC_DEFAULT', directory=str(output),
        filepath=str(existing)) == {'FINISHED'}
    assert destinations[-1] == output / 'new-particles', 'remembered filename hijacked the chosen parent'
    assert addon.mod_export_directory(output, str(existing), 'new-particles') == output / 'new-particles'
    # Blender supplies the absolute current directory when no child directory
    # is selected; unlike `files`, this never falls back to the filename field.
    assert bpy.ops.eiem.export_package('EXEC_DEFAULT', directory=str(output),
        filepath=str(existing), dirs=[{'name': str(output)}]) == {'FINISHED'}
    assert destinations[-1] == output / 'new-particles'
    invoke_in_background = True
    bpy.context.scene.eiem_export_mod_name = 'new-particles'
    assert bpy.ops.eiem.export_package('INVOKE_DEFAULT', directory=str(output),
        filepath=str(existing)) == {'FINISHED'}
    assert destinations[-1] == output / 'new-particles', 'picker adopted a stale filename as a Mod selection'
    invoke_in_background = False
    bpy.context.scene.eiem_export_mod_name = 'previous-name'
    assert bpy.ops.eiem.export_package('EXEC_DEFAULT', directory=str(existing),
        filepath=str(existing / 'previous-name')) == {'FINISHED'}
    assert destinations[-1] == existing
    assert bpy.context.scene.eiem_export_mod_name == existing.name
    invoke_in_background = True
    bpy.context.scene.eiem_export_mod_name = 'another-old-name'
    assert bpy.ops.eiem.export_package('INVOKE_DEFAULT', directory=str(existing),
        filepath=str(existing / 'another-old-name')) == {'FINISHED'}
    assert destinations[-1] == existing and bpy.context.scene.eiem_export_mod_name == existing.name
    assert bpy.ops.eiem.export_package.get_rna_type().properties['dirs'].is_skip_save
    # Selecting the directory in its parent (without entering it) is the same
    # operation; Blender then reports the child as filepath.
    bpy.context.scene.eiem_export_mod_name = 'stale-name'
    assert bpy.ops.eiem.export_package('INVOKE_DEFAULT', directory=str(output),
        filepath=str(existing), dirs=[{'name': existing.name}]) == {'FINISHED'}
    assert destinations[-1] == existing and bpy.context.scene.eiem_export_mod_name == existing.name
    unmarked = output / 'selected-without-manifest'
    unmarked.mkdir(exist_ok=True)
    (unmarked / 'notes.txt').write_text('keep', encoding='utf-8')
    bpy.context.scene.eiem_export_mod_name = 'stale-name'
    assert bpy.ops.eiem.export_package('INVOKE_DEFAULT', directory=str(output),
        filepath=str(unmarked), dirs=[{'name': unmarked.name}]) == {'FINISHED'}
    assert destinations[-1] == unmarked and bpy.context.scene.eiem_export_mod_name == unmarked.name
    report = dict(passed=True, normalDialogUsesVisibleDestination=True,
        legacyRememberedOverrideCleared=True, quickExactDestinationPreserved=True,
        overrideDoesNotPersist=True, blankNameGetsDefault=True,
        selectedExistingModReplacesItself=True, selectedDirectoryWithoutManifest=True,
        staleExistingFilenameIgnored=True)
    (output / 'report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    print('PASS EXPORT DESTINATION ' + json.dumps(report), flush=True)
finally:
    (addon.selected_export_resources, addon.ExportHelper.invoke, addon.export_package) = original
    addon.EFF_OT_export.execute = real_execute
    package.unregister()
if not bpy.app.background:
    bpy.ops.wm.quit_blender()
