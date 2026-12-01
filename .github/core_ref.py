import argparse
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / 'release'))
from release import ReleaseError, dependency, feature_closure, version
import storage


def pinned_ref(manifest):
    pin = dependency(manifest)
    if {'path', 'branch', 'tag', 'registry'} & pin.keys():
        raise ReleaseError(f'minigraf: expected registry version or Git revision, got {pin!r}')
    if 'git' in pin:
        if pin['git'] not in {'https://github.com/project-minigraf/minigraf', 'https://github.com/project-minigraf/minigraf.git'}:
            raise ReleaseError(f'minigraf: unexpected core repository {pin["git"]!r}')
        rev = pin.get('rev', '')
        if not isinstance(rev, str) or not re.fullmatch('[0-9a-f]{40}', rev):
            raise ReleaseError(f'minigraf: expected full Git revision, got {rev!r}')
        return rev
    if 'rev' in pin:
        raise ReleaseError(f'minigraf: revision without Git source {pin!r}')
    tag = 'v' + pin.get('version', '').removeprefix('=')
    return version(tag)['tag']


def core_sha(ref):
    if re.fullmatch('[0-9a-f]{40}', ref):
        return ref
    version(ref)
    obj = storage.api(f'repos/project-minigraf/minigraf/git/ref/tags/{ref}')['object']
    if obj['type'] == 'tag':
        obj = storage.api(f'repos/project-minigraf/minigraf/git/tags/{obj["sha"]}')['object']
    if obj['type'] != 'commit' or not re.fullmatch('[0-9a-f]{40}', obj['sha']):
        raise ReleaseError(f'WASI core tag {ref}: expected commit SHA, got {obj!r}')
    return obj['sha']


def select(manifest, requested=''):
    ref = pinned_ref(manifest)
    sha = core_sha(ref)
    if requested not in {'', ref, sha}:
        raise ReleaseError(f'WASI core ref {requested!r} differs from source pin {ref}')
    return sha


def check_core(manifest, sha, expected, graph):
    ref = pinned_ref(manifest)
    if (not isinstance(sha, str) or not re.fullmatch('[0-9a-f]{40}', sha)
            or sha != expected or (not ref.startswith('v') and sha != ref)):
        raise ReleaseError(f'WASI core SHA {sha}: expected {expected} from {ref}')
    root = graph['resolve']['root']
    packages = [p for p in graph['packages'] if p['id'] == root]
    nodes = [n for n in graph['resolve']['nodes'] if n['id'] == root]
    if (len(packages) != 1 or len(nodes) != 1 or packages[0]['name'] != 'minigraf'
            or packages[0]['source'] is not None
            or (ref.startswith('v') and packages[0]['version'] != ref[1:])
            or sorted(nodes[0]['features']) != feature_closure({}, packages[0]['features'])):
        raise ReleaseError(f'WASI core {sha}: wrong root package, version or features for {ref}')
    return dict(sha=sha, version=packages[0]['version'], features=sorted(nodes[0]['features']),
                target='wasm32-wasip1')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--requested-ref', default='')
    parser.add_argument('--sha')
    parser.add_argument('--expected')
    parser.add_argument('--metadata', type=Path)
    args = parser.parse_args()
    try:
        manifest = args.manifest.read_text()
        if args.metadata:
            print(json.dumps(check_core(manifest, args.sha, args.expected,
                                        json.loads(args.metadata.read_text())), sort_keys=True))
        else:
            print('ref=' + select(manifest, args.requested_ref))
    except (ReleaseError, OSError, ValueError, KeyError) as error:
        sys.exit(str(error))
