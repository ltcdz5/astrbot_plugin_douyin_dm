import importlib.util
import ast
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('build_packages', ROOT / 'scripts' / 'build_packages.py')
BUILD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BUILD)


def test_astrbot_archive_contains_runtime_modules():
    required = {
        'comment_share.py',
        'media_reply.py',
        'reply_context.py',
        'sticker_identity.py',
        'mimi_douyin/image_perception.py',
        'mimi_douyin/image_sampling.py',
        'mimi_douyin/browser/comment_sample.mjs',
    }

    assert required <= (set(BUILD.NATIVE) | set(BUILD.SHARED))


def test_modules_used_by_the_shared_engine_ship_in_both_editions():
    assert {
        'mimi_douyin/image_perception.py',
        'mimi_douyin/image_sampling.py',
        'mimi_douyin/browser/comment_sample.mjs',
    } <= set(BUILD.SHARED)


def test_astrbot_archive_contains_every_relative_python_import():
    included = set(BUILD.NATIVE) | set(BUILD.SHARED)
    for relative in included:
        if not relative.endswith('.py'):
            continue
        path = ROOT / relative
        if not path.exists():
            continue
        tree = ast.parse(path.read_text(encoding='utf-8'))
        package = relative.rsplit('/', 1)[0].replace('/', '.') if '/' in relative else ''
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.level:
                continue
            parent = package.split('.')
            if not path.name == '__init__.py':
                parent = parent[:-(node.level - 1)]
            else:
                parent = parent[:-(node.level - 1)] if node.level > 1 else parent
            target = '.'.join(part for part in [*parent, node.module or ''] if part)
            if not target:
                continue
            module_path = target.replace('.', '/')
            candidates = {module_path + '.py', module_path + '/__init__.py'}
            if any(candidate in included for candidate in candidates):
                continue
            assert not (ROOT / candidates.pop()).exists(), f'{relative}:{node.lineno} imports unbundled {target}'


def test_astrbot_archive_omits_removed_voice_features():
    assert not {'tts.py', 'rvc.py', 'recording.py', 'batch_import.py'} & set(BUILD.NATIVE)
    source = (ROOT / 'main.py').read_text(encoding='utf-8')
    assert 'from .tts import' not in source
    assert 'from .recording import' not in source
    assert 'from .rvc import' not in source
    assert "action=='test_voice_send'" not in source
    assert 'send_record(job_id' not in source
    assert 'Record' not in (ROOT / 'bridge.py').read_text(encoding='utf-8')
    assert not (ROOT / 'recording.py').exists()
    worker = (ROOT / 'mimi_douyin' / 'browser' / 'worker.mjs').read_text(encoding='utf-8')
    assert 'sendRecord' not in worker
    assert 'inspectVoice' not in worker


def test_plugin_versions_match():
    project = (ROOT / 'pyproject.toml').read_text(encoding='utf-8')
    package = (ROOT / 'mimi_douyin' / '__init__.py').read_text(encoding='utf-8')
    metadata = (ROOT / 'metadata.yaml').read_text(encoding='utf-8')
    project_version = re.search(r'^version\s*=\s*"([^"]+)"', project, re.M).group(1)
    package_version = re.search(r'__version__\s*=\s*"([^"]+)"', package).group(1)
    metadata_version = re.search(r'^version:\s*["\']?([^\s"\']+)', metadata, re.M).group(1)

    assert project_version == package_version == metadata_version


def test_astrbot_metadata_and_license_identify_the_fork():
    metadata = (ROOT / 'metadata.yaml').read_text(encoding='utf-8')
    license_text = (ROOT / 'LICENSE').read_text(encoding='utf-8')
    attribution_text = (ROOT / 'ATTRIBUTIONS.md').read_text(encoding='utf-8')

    assert re.search(r'^author: ltcdz5$', metadata, re.M)
    assert re.search(r'^category: platform_adapter$', metadata, re.M)
    assert '  - astrbot-plugin' in metadata
    assert 'name: vivi' in metadata and 'name: ltcdz5' in metadata
    assert 'Copyright (c) 2026 lxy005tt-collab' in license_text
    assert 'Copyright (c) 2026 ltcdz5 (modifications)' in license_text
    assert 'community-maintained fork' in attribution_text
    assert 'License :: OSI Approved :: MIT License' in (ROOT / 'pyproject.toml').read_text(encoding='utf-8')
