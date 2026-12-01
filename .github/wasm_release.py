"""WASM binding workflow adapter."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).parent / 'release'))

import release
from release import ReleaseError
import storage

SETTINGS = json.loads((Path(__file__).parent / 'release/config.json').read_text())


def stamp_readme(source, plan):
    readme = source / 'README.md'
    text = readme.read_text()
    for name in SETTINGS['packages']:
        install = 'npm install ' + name + ('@' + plan['semver'] if plan['prerelease'] else '')
        text, count = re.subn(r'`npm install ' + re.escape(name) + r'(?:@[^`\s]+)?`',
                             '`' + install + '`', text)
        if count != 1:
            raise ReleaseError(f'{readme}: expected one installation command for {name}')
    readme.write_text(text)


def source_line(source):
    contract = (source / 'consumer-test/browser/contract.js').read_text()
    line = 3 if 'mem.prepare(' in contract else 2
    browser = source / 'consumer-test/browser'
    required = ['driver.mjs', 'contract.js']
    if line == 3:
        required += ['opfs-example-worker.js', 'opfs.html', 'opfs.js', 'opfs-worker.js',
                     'incoming-refs.ts', 'incoming-refs.js']
    missing = [name for name in required if not (browser / name).is_file()]
    if missing:
        raise ReleaseError(f'{line}.x source missing consumer checks: {missing}')
    driver = (browser / 'driver.mjs').read_text()
    if line == 3 and 'const engines = { chromium, firefox, webkit };' not in driver:
        raise ReleaseError('3.x source requires Chromium, Firefox and WebKit engines')
    if line == 2 and ('await chromium.launch()' not in driver or (browser / 'opfs.html').exists()):
        raise ReleaseError('unknown 2.x browser contract; cannot report actual engines')
    return line


def matrix_for_line(line):
    browsers = [('ubuntu-24.04', 'chromium')]
    if line == 3:
        browsers += [('ubuntu-24.04', 'firefox'), ('ubuntu-24.04', 'webkit'), ('macos-15', 'webkit')]
    legs = [dict(package='browser', os=os_name, browser=engine, leg=f'browser-{os_name}-{engine}')
            for os_name, engine in browsers]
    legs += [dict(package='wasi', os=os_name, browser='', leg=f'wasi-{os_name}')
             for os_name in ['ubuntu-latest', 'macos-15', 'windows-latest']]
    return dict(include=legs)


def consumer_matrix(source):
    return matrix_for_line(source_line(source))


def stamp_package(source, package, version, sha=''):
    if version != '0.0.0-ci':
        release.version('v' + version)
    directory = source / ('pkg' if package == 'browser' else 'wasi-pkg')
    path = directory / 'package.json'
    value = json.loads(path.read_text())
    value.update(name='@minigraf/' + package, version=version)
    if package == 'browser':
        storage_name = 'IndexedDB or OPFS' if source_line(source) == 3 else 'IndexedDB'
        value['description'] = ('Minigraf for the browser: a bi-temporal graph database with Datalog queries, '
                                'persisted in ' + storage_name)
    elif package == 'wasi':
        if not re.fullmatch('[0-9a-f]{40}', sha):
            raise ReleaseError(f'WASI core SHA must be exact: {sha!r}')
        value['minigrafCoreSha'] = sha
    else:
        raise ReleaseError(f'unknown package {package}')
    value['files'] = list(dict.fromkeys(value.get('files', []) + ['LICENSE-MIT', 'LICENSE-APACHE']))
    storage.write_json(path, value)


def check_tarballs(dist, version, wasi_sha=None):
    packages = {}
    for path in sorted(dist.glob('*.tgz')):
        with tarfile.open(path) as archive:
            names = archive.getnames()
            if names.count('package/package.json') != 1:
                raise ReleaseError(f'{path.name}: expected one package.json')
            package = json.load(archive.extractfile('package/package.json'))
            name = package['name']
            if package['version'] != version:
                raise ReleaseError(f'{path.name}: expected version {version}, got {package["version"]}')
            if name not in SETTINGS['packages'] or name in packages:
                raise ReleaseError(f'{path.name}: unexpected or duplicate package {name}')
            expected = name.replace('@', '').replace('/', '-') + '-' + version + '.tgz'
            if path.name != expected:
                raise ReleaseError(f'{path.name}: expected filename {expected}')
            required = ['README.md', 'LICENSE-MIT', 'LICENSE-APACHE']
            if name == '@minigraf/browser':
                required += ['minigraf_wasm.js', 'minigraf_wasm.d.ts', 'minigraf_wasm_bg.wasm']
            else:
                required += ['index.js', 'index.d.ts', 'minigraf-wasi.wasm']
                sha = package.get('minigrafCoreSha', '')
                if not re.fullmatch('[0-9a-f]{40}', sha) or (wasi_sha and sha != wasi_sha):
                    raise ReleaseError(f'{path.name}: wrong WASI core SHA {sha!r}, expected {wasi_sha}')
            for file in required:
                member = 'package/' + file
                if names.count(member) != 1 or not archive.getmember(member).isfile():
                    raise ReleaseError(f'{path.name}: missing or invalid {file}')
            packages[name] = path
    if set(packages) != set(SETTINGS['packages']):
        raise ReleaseError(f'npm package set: expected {SETTINGS["packages"]}, got {sorted(packages)}')
    return packages


def seal(plan, dist, receipts):
    check_tarballs(dist, plan['semver'], plan['wasi_core_sha'])
    artifacts = storage.digests(dist, '*.tgz')
    browser = json.loads((dist / 'provenance-browser.json').read_text())
    wasi = json.loads((dist / 'provenance-wasi.json').read_text())
    if (browser != dict(prepared_sha=plan['prepared_sha'], dependency=plan['dependency'])
            or wasi['sha'] != plan['wasi_core_sha'] or wasi['version'] != plan['dependency']['version']):
        raise ReleaseError('conflicting browser/WASI provenance evidence')
    if storage.sha256(dist / 'wasi-Cargo.lock') != wasi['lock_digest']:
        raise ReleaseError('WASI core lockfile differs from build evidence')
    consumers = {}
    for item in matrix_for_line(plan['source_line'])['include']:
        leg = item['leg']
        receipt = receipts / f'consumer-{leg}.json'
        if not receipt.is_file():
            raise ReleaseError(f'missing tested evidence for {leg}')
        result = json.loads(receipt.read_text())
        if result != dict(leg=leg, result='success', mode='local', version=plan['semver'],
                          prepared_sha=plan['prepared_sha'], artifacts=artifacts, browser=item['browser']):
            raise ReleaseError(f'conflicting consumer evidence for {leg}')
        consumers[leg] = result['result']
    return release.identity_record(dict(plan, wasi_dependency=wasi), artifacts, consumers)


def locked_commands(source, commands):
    lock = storage.sha256(source / 'Cargo.lock')
    for args in commands:
        command(args, cwd=source)
        if storage.sha256(source / 'Cargo.lock') != lock:
            raise ReleaseError('Cargo.lock changed during locked build')


def core_sha(dependency):
    if dependency['kind'] == 'candidate':
        sha = dependency['git_sha']
    else:
        tag = 'v' + dependency['version']
        obj = storage.api(f'repos/project-minigraf/minigraf/git/ref/tags/{tag}')['object']
        if obj['type'] == 'tag':
            obj = storage.api(f'repos/project-minigraf/minigraf/git/tags/{obj["sha"]}')['object']
        if obj['type'] != 'commit':
            raise ReleaseError(f'WASI core tag {tag}: expected commit, got {obj}')
        sha = obj['sha']
    if not re.fullmatch('[0-9a-f]{40}', sha):
        raise ReleaseError(f'WASI core SHA must be exact: {sha!r}')
    return sha


def check_core(core, selection):
    sha = command(['git', 'rev-parse', 'HEAD'], cwd=core, capture=True)
    if sha != selection['wasi_core_sha']:
        raise ReleaseError(f'WASI core SHA {sha}: expected {selection["wasi_core_sha"]}')
    if not (core / 'Cargo.lock').is_file():
        command(['cargo', 'generate-lockfile'], cwd=core)
    lock = storage.sha256(core / 'Cargo.lock')
    graph = json.loads(command(['cargo', 'metadata', '--locked', '--format-version', '1',
                                '--filter-platform', 'wasm32-wasip1'], cwd=core, capture=True))
    packages = [p for p in graph['packages'] if p['id'] == graph['resolve']['root']]
    nodes = [n for n in graph['resolve']['nodes'] if n['id'] == graph['resolve']['root']]
    if (len(packages) != 1 or len(nodes) != 1 or packages[0]['name'] != 'minigraf'
            or packages[0]['source'] is not None or packages[0]['version'] != selection['dependency']['version']
            or sorted(nodes[0]['features']) != release.feature_closure({}, packages[0]['features'])
            or storage.sha256(core / 'Cargo.lock') != lock):
        raise ReleaseError(f'WASI core {sha}: wrong version, features or lockfile')
    return dict(sha=sha, version=packages[0]['version'], features=sorted(nodes[0]['features']),
                lock_digest=lock, target='wasm32-wasip1')


def select_build(source, plan, destination):
    dependency = check_source(source, 'wasm32-unknown-unknown', plan)
    sha = core_sha(dependency)
    if plan and (dependency != plan['dependency'] or sha != plan['wasi_core_sha']
                 or storage.sha256(source / 'Cargo.lock') != plan['lock_digest']):
        raise ReleaseError('browser/WASI source differs from prepared evidence')
    selection = dict(dependency=dependency, wasi_core_sha=sha, source_line=source_line(source),
                     prepared_sha=command(['git', 'rev-parse', 'HEAD'], cwd=source, capture=True))
    storage.write_json(destination, selection)
    return selection


def build_packages(source, core, dist, version, selection):
    dist.mkdir(parents=True, exist_ok=True)
    browser_lock = storage.sha256(source / 'Cargo.lock')
    wasi = check_core(core, selection)
    locked_commands(source, [['wasm-pack', 'build', '--target', 'web', '--features', 'browser', '--locked']])
    locked_commands(core, [['cargo', 'build', '--locked', '--target', 'wasm32-wasip1', '--release', '--bin', 'minigraf']])
    target = Path(os.environ.get('CARGO_TARGET_DIR', str(core / 'target')))
    shutil.copy2(target / 'wasm32-wasip1/release/minigraf.wasm', source / 'wasi-pkg/minigraf-wasi.wasm')
    for package, directory in [('browser', 'pkg'), ('wasi', 'wasi-pkg')]:
        for license_file in ['LICENSE-MIT', 'LICENSE-APACHE']:
            shutil.copy2(source / license_file, source / directory / license_file)
        stamp_package(source, package, version, selection['wasi_core_sha'])
        if package == 'wasi':
            command(['npm', 'test'], cwd=source / directory)
        command(['npm', 'pack', '--pack-destination', str(dist.resolve())], cwd=source / directory)
    if storage.sha256(source / 'Cargo.lock') != browser_lock or storage.sha256(core / 'Cargo.lock') != wasi['lock_digest']:
        raise ReleaseError('Cargo.lock changed during packaging')
    check_tarballs(dist, version, selection['wasi_core_sha'])
    storage.write_json(dist / 'provenance-browser.json',
                       dict(dependency=selection['dependency'], prepared_sha=selection['prepared_sha']))
    storage.write_json(dist / 'provenance-wasi.json', wasi)
    shutil.copy2(core / 'Cargo.lock', dist / 'wasi-Cargo.lock')


def readme_sync(source):
    checks = [('README.md', 'browser/quickstart.js', '## Browser (`@minigraf/browser`)'),
              ('README.md', 'wasi/repl.mjs', '## WASI (`@minigraf/wasi`)'),
              ('wasi-pkg/README.md', 'wasi/repl.mjs', '')]
    if source_line(source) == 3:
        checks.append(('README.md', 'browser/opfs-example-worker.js', '### OPFS worker'))
    for readme, consumer_file, heading in checks:
        command([sys.executable, '-I', 'consumer-test/readme_sync.py', readme,
                 'consumer-test/' + consumer_file] + ([heading] if heading else []), cwd=source)


def command(args, cwd=None, capture=False):
    if sys.platform == 'win32' and args[0] in {'npm', 'npx'}:
        args = [args[0] + '.cmd', *args[1:]]
    result = subprocess.run(args, cwd=cwd, text=True, check=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout.strip() if capture else None


def npm_version(name, version):
    return storage.read_json(f'https://registry.npmjs.org/{quote(name, safe="")}/{version}', absent_ok=True)


def npm_channels():
    channels = {}
    for name in SETTINGS['packages']:
        tags = storage.read_json(f'https://registry.npmjs.org/-/package/{quote(name, safe="")}/dist-tags', absent_ok=True)
        if tags is not None and (not isinstance(tags, dict) or not all(isinstance(v, str) for v in tags.values())):
            raise ReleaseError(f'npm {name}: invalid dist-tags response')
        channels[name] = tags if tags is not None else {}
    return channels


def verify_npm_digest(name, version, path, metadata):
    message = f'recovery-conflict: npm {name}@{version} differs from original {path.name}'
    if metadata.get('name') != name or metadata.get('version') != version:
        raise ReleaseError(message + ': wrong package identity')
    dist = metadata.get('dist', {})
    data = path.read_bytes()
    checked = False
    if dist.get('integrity'):
        integrity = dist['integrity']
        expected = 'sha512-' + base64.b64encode(hashlib.sha512(data).digest()).decode()
        if integrity != expected:
            raise ReleaseError(message + ': integrity digest mismatch')
        checked = True
    if dist.get('shasum'):
        if dist['shasum'] != hashlib.sha1(data).hexdigest():
            raise ReleaseError(message + ': shasum digest mismatch')
        checked = True
    if not checked:
        raise ReleaseError(message + ': no registry digest')


def publication_files(plan, target):
    require_production(plan)
    original = restore(tag_pointer(plan), plan['repository'], plan['default_branch'], target / 'original')
    for key in ['tag', 'prepared_sha', 'source_branch', 'write_target', 'semver', 'wasi_core_sha']:
        if original[key] != plan[key]:
            raise ReleaseError(f'recovery-conflict: {plan["tag"]} original {key} differs')
    dist = target / 'original/dist'
    release.reconcile(original['artifacts'], storage.digests(dist, '*.tgz'), {})
    packages = check_tarballs(dist, plan['semver'], plan['wasi_core_sha'])
    missing = []
    for name in SETTINGS['packages']:
        metadata = npm_version(name, plan['semver'])
        if metadata is None:
            missing.append(name)
        else:
            verify_npm_digest(name, plan['semver'], packages[name], metadata)
    return packages, missing


def confirm_npm_version(name, version, path):
    for attempt in range(20):
        metadata = npm_version(name, version)
        if metadata is not None:
            verify_npm_digest(name, version, path, metadata)
            return
        if attempt < 19:
            time.sleep(15)
    raise ReleaseError(f'npm {name}@{version}: published version not visible after 20 attempts')


def verify_channels(before, after, decision, version):
    channel = decision['channel']
    for name, tags in before.items():
        for tag, value in tags.items():
            if tag not in after[name] or release.semver_key(after[name][tag]) < release.semver_key(value):
                raise ReleaseError(f'npm {name}: channel {tag} moved backwards or disappeared')
        expected = version if name in decision['update'] else tags.get(channel)
        if after[name].get(channel) != expected:
            raise ReleaseError(f'npm {name}: expected {channel}={expected}, got {after[name].get(channel)}')


def npm_summary(target, channel, uploaded, channels, outcome, error=''):
    disagreements = {}
    for tag in sorted({t for tags in channels.values() for t in tags}):
        values = {name: tags.get(tag) for name, tags in channels.items()}
        if len(set(values.values())) > 1:
            disagreements[tag] = values
    result = dict(channel=channel, uploaded=uploaded, channels=channels, result=outcome,
                  disagreements=disagreements, channel_read_error=error)
    storage.write_json(target / 'npm.json', result)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as stream:
            stream.write('## npm reconciliation\n```json\n' + json.dumps(result, indent=2) + '\n```\n')
    return result


def publish_release(plan, target):
    require_production(plan)
    packages, missing = publication_files(plan, target)
    channels = npm_channels()
    decision = release.npm_decision(plan['tag'], channels)
    channel, version = decision['channel'], plan['semver']
    uploaded, after, outcome = [], None, 'failure'
    try:
        for name in missing:
            publish_tag = decision['publish_tags'][name]
            if publish_tag in channels[name] and release.semver_key(channels[name][publish_tag]) > release.semver_key(version):
                raise ReleaseError(f'npm {name}@{version}: publishing would move {publish_tag} backwards from {channels[name][publish_tag]}')
        for name in missing:
            command(['npm', 'publish', str(packages[name].resolve()), '--access', 'public',
                     '--tag', decision['publish_tags'][name], '--ignore-scripts'])
            uploaded.append(name)
            confirm_npm_version(name, version, packages[name])
        for name in decision['update']:
            if name not in missing:
                try:
                    command(['npm', 'dist-tag', 'add', f'{name}@{version}', channel])
                except subprocess.CalledProcessError as error:
                    raise ReleaseError(f'npm {name}@{version}: repair of tag {channel} failed; '
                                       'the release.yml trusted publisher requires Allow npm dist-tag '
                                       f'in this package’s npm settings (npm exit {error.returncode})') from error
        after = npm_channels()
        verify_channels(channels, after, decision, version)
        outcome = 'success'
    finally:
        error = ''
        if after is None:
            try:
                after = npm_channels()
            except ReleaseError as failed_read:
                after, error = {}, str(failed_read)
        result = npm_summary(target, channel, uploaded, after, outcome, error)
    return result


def plan_release(event, env):
    manual = env['GITHUB_EVENT_NAME'] == 'workflow_dispatch'
    inputs = event.get('inputs', {}) if manual else event.get('client_payload', {})
    tag = inputs.get('version', '')
    release.version(tag)
    repository = env['GITHUB_REPOSITORY']
    default = storage.api(f'repos/{repository}')['default_branch']
    plan = release.route(tag, env['GITHUB_EVENT_NAME'], env['GITHUB_WORKFLOW_REF'], default, repository,
                         rehearsal=manual and inputs.get('rehearsal') in (True, 'true'),
                         alias=inputs.get('source_alias', '') if manual else '',
                         candidate=inputs.get('candidate', '') if manual else '')
    plan.update(repository=repository, default_branch=default, workflow_sha=env['GITHUB_WORKFLOW_SHA'],
                origin={'run_id': int(env['GITHUB_RUN_ID']), 'attempt': int(env['GITHUB_RUN_ATTEMPT'])})
    tag_ref = storage.api(f'repos/{repository}/git/ref/tags/{tag}', absent_ok=True)
    plan['production_decision'] = 'resume' if tag_ref else 'prepare'
    plan['resume'] = bool(tag_ref) and not plan['rehearsal']
    if env.get('GITHUB_OUTPUT'):
        outputs({key: plan[key] for key in ['tag', 'semver', 'rehearsal', 'resume']})
    plan['source_sha'] = storage.branch_sha(repository, plan['source_branch'])
    if plan['resume']:
        if tag_ref['object']['type'] != 'tag':
            raise ReleaseError(f'recovery-conflict: {tag} has no original evidence pointer')
        obj = storage.api(f"repos/{repository}/git/tags/{tag_ref['object']['sha']}")
        try:
            pointer = json.loads(obj['message'])
            if obj['object']['type'] != 'commit' or pointer['prepared_sha'] != obj['object']['sha']:
                raise ValueError('tag commit does not match evidence pointer')
        except (ValueError, KeyError) as error:
            raise ReleaseError(f'recovery-conflict: invalid evidence pointer in {tag}: {error}') from error
        plan['pointer'] = pointer
        plan['prepared_sha'] = obj['object']['sha']
    elif not plan['rehearsal']:
        for name in SETTINGS['packages']:
            if npm_version(name, plan['semver']) is not None:
                raise ReleaseError(f'recovery-conflict: npm {name}@{tag} exists without original tagged evidence')
    return plan


def restore(pointer, repository, default_branch, target):
    try:
        identity = pointer['identity']
        origin = identity['origin']
        workflow = storage.api(f'repos/{repository}/actions/workflows/release.yml')
        run = storage.api(f"repos/{repository}/actions/runs/{origin['run_id']}")
        artifact = storage.api(f"repos/{repository}/actions/artifacts/{pointer['artifact_id']}")
        jobs = storage.pages(f"repos/{repository}/actions/runs/{origin['run_id']}/attempts/{origin['attempt']}/jobs", 'jobs')
        release.authenticate_origin(identity, run, artifact, jobs, repository, default_branch, workflow['id'])
        if artifact['digest'] != 'sha256:' + pointer['artifact_digest']:
            raise ReleaseError('artifact archive digest differs from tag pointer')
        data = storage.read_bytes(f"https://api.github.com/repos/{repository}/actions/artifacts/{pointer['artifact_id']}/zip")
        target.mkdir(parents=True, exist_ok=True)
        archive = target / 'original.zip'
        archive.write_bytes(data)
        if storage.sha256(archive) != pointer['artifact_digest']:
            raise ReleaseError('original artifact archive digest mismatch')
        storage.extract(archive, target)
        recovered = json.loads((target / 'release.json').read_text())
        if recovered != identity:
            raise ReleaseError('original identity differs from tag pointer')
        release.reconcile(identity['artifacts'], storage.digests(target / 'dist', '*.tgz'), {})
        archive.unlink()
        return identity
    except (ReleaseError, KeyError, ValueError, OSError, zipfile.BadZipFile) as error:
        raise ReleaseError(f'recovery-conflict: original evidence unavailable or invalid: {error}') from error


def wait_registry(semver, attempts=20):
    reason = 'missing or yanked'
    for attempt in range(attempts):
        try:
            body = storage.read_bytes('https://index.crates.io/mi/ni/minigraf').decode()
            entries = [json.loads(line) for line in body.splitlines()]
            matches = [entry for entry in entries if entry['vers'] == semver]
            if len(matches) == 1 and matches[0]['yanked'] is False:
                return
        except (ReleaseError, ValueError, KeyError) as error:
            reason = str(error)
        if attempt + 1 < attempts:
            time.sleep(15)
    raise ReleaseError(f'minigraf {semver}: registry index not ready after {attempts} attempts ({reason})')


def check_source(source, target, plan=None):
    manifest = (source / 'Cargo.toml').read_text()
    declaration = release.dependency(manifest)
    if plan:
        semver, candidate = plan['semver'], plan['candidate']
    else:
        candidate = declaration.get('rev', '')
        semver = None
        if 'git' in declaration and not re.fullmatch('[0-9a-f]{40}', candidate):
            raise ReleaseError(f'minigraf: CI requires an exact Git revision, got {candidate!r}')
    args = ['cargo', 'metadata', '--locked', '--format-version', '1', '--filter-platform', target]
    if target == 'wasm32-unknown-unknown':
        args += ['--features', 'browser']
    metadata = json.loads(command(args, cwd=source, capture=True))
    return release.provenance(manifest, (source / 'Cargo.lock').read_text(), metadata, semver, candidate)


def is_ancestor(source, ancestor, descendant):
    result = subprocess.run(['git', 'merge-base', '--is-ancestor', ancestor, descendant], cwd=source)
    if result.returncode not in (0, 1):
        raise ReleaseError(f'git ancestry check failed for {ancestor} in {descendant}')
    return result.returncode == 0


def prepare(plan, source, transport):
    transport.mkdir(parents=True, exist_ok=True)
    if plan['resume']:
        command(['git', 'fetch', 'origin', f"refs/heads/{plan['source_branch']}"], cwd=source)
        release.resume_decision(plan['prepared_sha'],
                                is_ancestor(source, plan['prepared_sha'], 'FETCH_HEAD'), True)
        command(['git', 'checkout', '--detach', plan['prepared_sha']], cwd=source)
        dependency = check_source(source, 'wasm32-unknown-unknown', plan)
        original = restore(plan['pointer'], plan['repository'], plan['default_branch'], transport / 'original')
        if (original['tag'] != plan['tag'] or original['prepared_sha'] != plan['prepared_sha']
                or original['dependency'] != dependency or original['source_branch'] != plan['source_branch']
                or original['write_target'] != plan['write_target']):
            raise ReleaseError(f"recovery-conflict: {plan['tag']} does not match original tested source")
        plan['dependency'] = dependency
    else:
        manifest = source / 'Cargo.toml'
        manifest.write_text(release.convert_manifest(manifest.read_text(), plan['semver'],
                            plan['candidate'], SETTINGS['core_url']))
        stamp_readme(source, plan)
        if not plan['candidate']:
            wait_registry(plan['semver'])
        command(['cargo', 'update', '-p', 'minigraf'], cwd=source)
        plan['dependency'] = check_source(source, 'wasm32-unknown-unknown', plan)
        command(['git', 'config', 'user.name', 'github-actions[bot]'], cwd=source)
        command(['git', 'config', 'user.email', 'github-actions[bot]@users.noreply.github.com'], cwd=source)
        command(['git', 'add', 'Cargo.toml', 'Cargo.lock', 'README.md'], cwd=source)
        diff = subprocess.run(['git', 'diff', '--cached', '--quiet'], cwd=source)
        if diff.returncode == 1:
            command(['git', 'commit', '-m', f"chore: release {plan['tag']}"], cwd=source)
        elif diff.returncode != 0:
            raise ReleaseError('git diff failed before release preparation')
        plan['prepared_sha'] = command(['git', 'rev-parse', 'HEAD'], cwd=source, capture=True)
        command(['git', 'bundle', 'create', str((transport / 'source.bundle').resolve()), 'HEAD'], cwd=source)
    plan['wasi_core_sha'] = core_sha(plan['dependency'])
    plan['source_line'] = source_line(source)
    if plan['resume'] and (original['wasi_core_sha'] != plan['wasi_core_sha'] or original['source_line'] != plan['source_line']):
        raise ReleaseError('recovery-conflict: original WASI core or source contract changed')
    plan['lock_digest'] = storage.sha256(source / 'Cargo.lock')
    storage.write_json(transport / 'plan.json', plan)
    return plan


def require_production(plan):
    if plan['rehearsal']:
        raise ReleaseError('rehearsal cannot enter a production write stage')


def tag_release(plan, source):
    require_production(plan)
    existing = storage.api(f"repos/{plan['repository']}/git/ref/tags/{plan['tag']}", absent_ok=True)
    if existing:
        pointer = tag_pointer(plan)
        if pointer != plan['pointer']:
            raise ReleaseError(f"recovery-conflict: {plan['tag']} has different tested evidence")
        return
    if plan['resume']:
        raise ReleaseError(f"recovery-conflict: original tag {plan['tag']} disappeared")
    branch = plan['write_target']
    remote = command(['git', 'ls-remote', '--exit-code', 'origin', f'refs/heads/{branch}'],
                     cwd=source, capture=True)
    if remote.split()[0] != plan['source_sha']:
        raise ReleaseError(f'branch {branch} advanced before tagging; prepare and test again')
    command(['git', 'config', 'user.name', 'github-actions[bot]'], cwd=source)
    command(['git', 'config', 'user.email', 'github-actions[bot]@users.noreply.github.com'], cwd=source)
    pointer_file = source.parent / 'tag-evidence.json'
    storage.write_json(pointer_file, plan['pointer'])
    command(['git', 'tag', '-a', plan['tag'], plan['prepared_sha'], '-F', str(pointer_file.resolve())], cwd=source)
    command(['git', 'push', '--atomic', 'origin', f"{plan['prepared_sha']}:refs/heads/{branch}",
             f"refs/tags/{plan['tag']}:refs/tags/{plan['tag']}"], cwd=source)


def tag_pointer(plan):
    ref = storage.api(f"repos/{plan['repository']}/git/ref/tags/{plan['tag']}")
    if ref['object']['type'] != 'tag':
        raise ReleaseError(f"recovery-conflict: {plan['tag']} lacks tested identity")
    tag = storage.api(f"repos/{plan['repository']}/git/tags/{ref['object']['sha']}")
    pointer = json.loads(tag['message'])
    if (tag['object']['type'] != 'commit' or tag['object']['sha'] != plan['prepared_sha']
            or pointer['prepared_sha'] != plan['prepared_sha']):
        raise ReleaseError(f"recovery-conflict: {plan['tag']} commit differs")
    return pointer


def materialize(source, prepared):
    plan = json.loads((prepared / 'plan.json').read_text())
    command(['git', 'fetch', str((prepared / 'source.bundle').resolve()), 'HEAD'], cwd=source)
    command(['git', 'checkout', '--detach', plan['prepared_sha']], cwd=source)
    if (command(['git', 'rev-parse', 'HEAD'], cwd=source, capture=True) != plan['prepared_sha']
            or storage.sha256(source / 'Cargo.lock') != plan['lock_digest']):
        raise ReleaseError('prepared commit or Cargo.lock does not match release plan')


def consumer(source, mode, dist, semver, leg, receipt):
    legs = {item['leg']: item for item in consumer_matrix(source)['include']}
    if leg not in legs:
        raise ReleaseError(f'unsupported consumer leg {leg} for selected source')
    item = legs[leg]
    sha = command(['git', 'rev-parse', 'HEAD'], cwd=source, capture=True)
    args = ['bash', 'consumer-test/run.sh', item['package'], mode]
    if mode == 'local':
        args.append(str(dist.resolve()))
    args.append(semver)
    artifacts = storage.digests(dist, '*.tgz') if mode == 'local' else {}
    result, engine = 'failure', ''
    try:
        env = dict(os.environ, BROWSER=item['browser'])
        output = subprocess.run(args, cwd=source, env=env, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, check=False)
        print(output.stdout, flush=True)
        if item['package'] == 'browser':
            if source_line(source) == 2:
                engine = 'chromium' if 'ok: README quick start' in output.stdout else ''
            else:
                engines = re.findall(r'^browser: (\S+) ', output.stdout, re.MULTILINE)
                engine = engines[0] if len(engines) == 1 else ''
        if output.returncode:
            raise subprocess.CalledProcessError(output.returncode, args)
        if engine != item['browser']:
            raise ReleaseError(f'{leg}: actual engine {engine!r} differs from {item["browser"]}')
        result = 'success'
    finally:
        value = dict(leg=leg, result=result, prepared_sha=sha, version=semver, mode=mode,
                     artifacts=artifacts, browser=engine)
        storage.write_json(receipt, value)
        if os.environ.get('GITHUB_STEP_SUMMARY'):
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as stream:
                stream.write(f'- Consumer {leg}: {result}; actual browser: {engine or "none"}\n')


def outputs(values):
    with open(os.environ['GITHUB_OUTPUT'], 'a') as stream:
        for key, value in values.items():
            if isinstance(value, (str, int, bool)):
                text = str(value).lower() if isinstance(value, bool) else str(value)
                if '\n' in text or '\r' in text:
                    raise ReleaseError(f'invalid output {key}')
                stream.write(f'{key}={text}\n')


def load_plan(path):
    return json.loads(path.read_text()) if path.is_file() else None


def summarize(args, plan):
    plan['artifacts'] = storage.digests(args.dist, '*.tgz')
    consumers = {item['leg']: 'not completed' for item in matrix_for_line(plan['source_line'])['include']}
    for path in args.receipts.glob('consumer-*.json'):
        receipt = json.loads(path.read_text())
        consumers[receipt['leg']] = receipt['result']
    summary = release.rehearsal_summary(plan, consumers, [], [])
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as stream:
        stream.write(summary)
    storage.write_json(args.evidence / 'rehearsal.json', dict(plan, consumers=consumers, pushed_refs=[], deleted_refs=[]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('stage', choices=['plan', 'prepare', 'materialize', 'select', 'matrix', 'readme', 'build', 'check-pack',
                                         'consumer', 'seal', 'tag', 'publish', 'summary'])
    parser.add_argument('--source', type=Path, default=Path('source'))
    parser.add_argument('--prepared', type=Path, default=Path('prepared'))
    parser.add_argument('--core', type=Path, default=Path('core'))
    parser.add_argument('--selection', type=Path, default=Path('selection.json'))
    parser.add_argument('--dist', type=Path, default=Path('dist'))
    parser.add_argument('--receipts', type=Path, default=Path('receipts'))
    parser.add_argument('--evidence', type=Path, default=Path('evidence'))
    args = parser.parse_args()
    plan = load_plan(args.prepared / 'plan.json')
    stage = args.stage
    if stage == 'plan':
        plan = plan_release(json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text()), os.environ)
        storage.write_json(args.prepared / 'plan.json', plan)
        outputs(dict(plan, checkout_sha=plan.get('prepared_sha', plan['source_sha']),
                     attempt=plan['origin']['attempt']))
    elif stage == 'prepare':
        outputs(prepare(plan, args.source, args.prepared))
    elif stage == 'materialize':
        materialize(args.source, args.prepared)
    elif stage == 'matrix':
        outputs({'matrix': json.dumps(consumer_matrix(args.source))})
    elif stage == 'readme':
        readme_sync(args.source)
    elif stage == 'select':
        outputs(select_build(args.source, plan, args.selection))
    elif stage == 'build':
        build_packages(args.source, args.core, args.dist, os.environ['VERSION'], json.loads(args.selection.read_text()))
    elif stage == 'check-pack':
        check_tarballs(args.dist, os.environ['VERSION'])
    elif stage == 'consumer':
        print(f"Consumer: {plan['tag'] if plan else os.environ.get('TAG', '')} / npm {os.environ['VERSION']}", flush=True)
        consumer(args.source, os.environ.get('CONSUMER_MODE', 'local'), args.dist, os.environ['VERSION'],
                 os.environ['LEG'], args.receipts / f"consumer-{os.environ['LEG']}.json")
    elif stage == 'seal':
        plan['origin'] = dict(run_id=int(os.environ['GITHUB_RUN_ID']), attempt=int(os.environ['GITHUB_RUN_ATTEMPT']))
        identity = seal(plan, args.dist, args.receipts)
        args.evidence.mkdir(parents=True, exist_ok=True)
        for source, name in [(args.prepared, 'prepared'), (args.dist, 'dist'), (args.receipts, 'receipts')]:
            shutil.copytree(source, args.evidence / name)
        storage.write_json(args.evidence / 'release.json', identity)
    elif stage == 'tag':
        if not plan['resume']:
            identity = json.loads((args.evidence / 'release.json').read_text())
            plan['pointer'] = dict(identity=identity, prepared_sha=plan['prepared_sha'],
                                   artifact_id=int(os.environ['ARTIFACT_ID']), artifact_digest=os.environ['ARTIFACT_DIGEST'])
            restore(plan['pointer'], plan['repository'], plan['default_branch'], args.evidence / 'authenticated')
        tag_release(plan, args.source)
    elif stage == 'publish':
        publish_release(plan, args.evidence)
    elif stage == 'summary':
        summarize(args, plan)


if __name__ == '__main__':
    try:
        main()
    except (ReleaseError, subprocess.CalledProcessError, KeyError, ValueError, OSError) as error:
        sys.exit(f'::error::{error}')
