"""Keep one reusable native source snapshot inside the .blend project."""
import base64
import json
from pathlib import Path

import bpy

from . import eiem_effect_document as document
from . import eiem_format
from .nativepack.author_source import source_read_lock


SOURCE_KEY = 'eff_effect_source_text'
SOURCE_FILES = (('sourceManifestSha256', 'source/manifest.json'),
                ('sourceEffectSha256', 'effect.json'))


def _matches(state, source):
    try:
        return all(document.digest(document.safe_path(source, relative).read_bytes()) == state[key].upper()
                   for key, relative in SOURCE_FILES)
    except (OSError, ValueError, KeyError):
        return False


def pack(state, source):
    source = Path(source).resolve()
    with source_read_lock(source):
        document.require(_matches(state, source), '特效来源与工程记录不一致，请选择原来导入的 .efffx')
        archive = eiem_format._effect_source_archive(source)
    digest = document.digest(archive)
    name = 'EFF Effect Source ' + digest[:32]
    text = bpy.data.texts.get(name)
    if not text or text.get('eff_effect_source_digest') != digest:
        text = bpy.data.texts.new(name)
        encoded = base64.b64encode(archive).decode('ascii')
        text.from_string('\n'.join(encoded[i:i + 4096] for i in range(0, len(encoded), 4096)))
        text['eff_effect_source_digest'] = digest
    return text


def cache_root():
    return Path(bpy.utils.user_resource('DATAFILES')).resolve() / 'eiem' / 'effect-project-sources'


def restore(state, text):
    digest = text.get('eff_effect_source_digest', '')
    archive = base64.b64decode(text.as_string().replace('\n', ''), validate=True)
    document.require(document.digest(archive) == digest, '工程内的 EFF 特效来源数据已损坏')
    source = eiem_format.materialize_effect_source(archive, cache_root())
    document.require(_matches(state, source), '工程内的 EFF 特效来源与当前特效不一致')
    state['source'] = str(source)


def ensure(root, state, *, migrate=False):
    """Restore a missing local compiler input without consulting any game index."""
    text = root.get(SOURCE_KEY)
    if text:
        digest = text.get('eff_effect_source_digest', '')
        expected = eiem_format.effect_source_cache_dir(cache_root(), digest)
        if not digest or state.get('source') != str(expected) or not _cache_present(expected, check_files=migrate):
            restore(state, text)
        return
    source = Path(state['source'])
    document.require(_cache_present(source, check_files=False),
                     root.name + ' 的旧解包来源已丢失。请在「构建工具」中恢复原来源。')
    if migrate:
        text = pack(state, source)
        restore(state, text)
        root[SOURCE_KEY] = text


def _cache_present(source, *, check_files):
    receipt = eiem_format._win_io_path(source / 'source' / 'generated-files.json')
    if not all(eiem_format._win_io_path(source / relative).is_file() for _, relative in SOURCE_FILES) or not receipt.is_file():
        return False
    if not check_files:
        return True
    # Only check presence here. The existing compiler input validation checks
    # the bytes before it can reuse an output.
    try:
        files = json.loads(receipt.read_bytes())['files']
        return all(eiem_format._win_io_path(document.safe_path(source, relative)).is_file() for relative in files)
    except (OSError, ValueError, KeyError, TypeError):
        return False
