import hashlib
import base64
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import tarfile
import shutil
from urllib.error import HTTPError
from urllib.parse import quote

import wasm_release as pipeline
import release
import storage


class NpmRegistry(unittest.TestCase):
    def test_registry_digest_is_checked_against_original_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'original.tgz'; path.write_bytes(b'original')
            metadata = {'name': 'minigraf', 'version': '3.0.0-alpha', 'dist': {
                'integrity': 'sha512-' + base64.b64encode(hashlib.sha512(b'original').digest()).decode(),
                'shasum': hashlib.sha1(b'original').hexdigest()}}
            pipeline.verify_npm_digest('minigraf', '3.0.0-alpha', path, metadata)
            for key, value in [('integrity', 'sha512-' + base64.b64encode(b'wrong').decode()), ('shasum', '0' * 40)]:
                bad = dict(metadata, dist=dict(metadata['dist'], **{key: value}))
                with self.subTest(key=key), self.assertRaisesRegex(release.ReleaseError, 'recovery-conflict.*minigraf'):
                    pipeline.verify_npm_digest('minigraf', '3.0.0-alpha', path, bad)
            with self.assertRaisesRegex(release.ReleaseError, 'digest'):
                pipeline.verify_npm_digest('minigraf', '3.0.0-alpha', path, dict(metadata, dist={}))

    def test_registry_errors_are_never_missing_versions_or_channels(self):
        for operation in [lambda: pipeline.npm_version('@minigraf/browser', '2.0.12'),
                          lambda: pipeline.npm_channels()]:
            for status in [401, 429, 500]:
                with patch('urllib.request.urlopen', side_effect=HTTPError('url', status, 'failure', {}, None)):
                    with self.assertRaisesRegex(release.ReleaseError, f'HTTP {status}'):
                        operation()
        with patch('urllib.request.urlopen', side_effect=HTTPError('url', 404, 'absent', {}, None)):
            self.assertIsNone(pipeline.npm_version('minigraf', '2.0.12'))
            self.assertEqual(pipeline.npm_channels(), {p: {} for p in pipeline.SETTINGS['packages']})


class NpmPublication(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.version = '3.0.0-alpha'
        self.calls = []
        self.channels = {p: {'latest': '2.0.12'} for p in pipeline.SETTINGS['packages']}
        self.published = {}

    def evidence(self):
        WasmArtifacts.tarballs(self, self.version)
        pointer, responses = EvidenceRecovery().fixture()
        identity = pointer['identity']
        identity.update(release.version('v' + self.version), source_branch='main', write_target='main',
                        artifacts=storage.digests(self.root, '*.tgz'), wasi_core_sha='d' * 40)
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as out:
            out.writestr('release.json', json.dumps(identity))
            for path in self.root.glob('*.tgz'):
                out.writestr('dist/' + path.name, path.read_bytes())
        digest = hashlib.sha256(archive.getvalue()).hexdigest()
        pointer['artifact_digest'] = digest
        responses['/repos/owner/repo/actions/artifacts/99']['digest'] = 'sha256:' + digest
        responses['/repos/owner/repo/actions/artifacts/99/zip'] = archive.getvalue()
        responses['/repos/owner/repo/git/ref/tags/v' + self.version] = {'object': {'type': 'tag', 'sha': 'e' * 40}}
        responses['/repos/owner/repo/git/tags/' + 'e' * 40] = {
            'object': {'type': 'commit', 'sha': 'c' * 40}, 'message': json.dumps(pointer)}
        self.responses = responses
        return dict(identity, default_branch='main')

    def metadata(self, name):
        path = self.root / (name.replace('@', '').replace('/', '-') + '-' + self.version + '.tgz')
        return {'name': name, 'version': self.version, 'dist': {
            'integrity': 'sha512-' + base64.b64encode(hashlib.sha512(path.read_bytes()).digest()).decode()}}

    def response(self, request, **kwargs):
        url = request.full_url
        if url.startswith('https://api.github.com'):
            value = self.responses[url.removeprefix('https://api.github.com')]
        else:
            for name in pipeline.SETTINGS['packages']:
                if url == 'https://registry.npmjs.org/' + quote(name, safe='') + '/' + self.version:
                    value = self.published.get(name)
                    if value is None:
                        raise HTTPError(url, 404, 'missing', {}, None)
                    break
                if url == 'https://registry.npmjs.org/-/package/' + quote(name, safe='') + '/dist-tags':
                    value = self.channels[name]
                    break
            else:
                raise AssertionError('unexpected URL ' + url)
        return io.BytesIO(value if isinstance(value, bytes) else json.dumps(value).encode())

    def run_command(self, args, **kwargs):
        self.calls.append(args)
        if args[:2] == ['npm', 'publish']:
            with tarfile.open(args[2]) as archive:
                name = json.load(archive.extractfile('package/package.json'))['name']
            self.published[name] = self.metadata(name)
            self.channels[name][args[args.index('--tag') + 1]] = self.version
        elif args[:3] == ['npm', 'dist-tag', 'add']:
            name, version = args[3].rsplit('@', 1)
            self.channels[name][args[4]] = version
        else:
            raise AssertionError('unexpected command ' + repr(args))
        return subprocess.CompletedProcess(args, 0, '')

    def publish(self, plan):
        with patch('urllib.request.urlopen', side_effect=self.response), patch('subprocess.run', side_effect=self.run_command):
            return pipeline.publish_release(plan, self.root / ('attempt-' + self.version + '-' + str(len(self.calls))))

    def test_partial_upload_uses_original_bytes_platforms_first_and_explicit_next(self):
        plan = self.evidence()
        self.published['@minigraf/browser'] = self.metadata('@minigraf/browser')
        result = self.publish(plan)
        uploads = [c for c in self.calls if c[:2] == ['npm', 'publish']]
        self.assertEqual(len(uploads), 1)
        self.assertTrue(uploads[-1][2].endswith('/minigraf-wasi-3.0.0-alpha.tgz'))
        self.assertEqual([c[c.index('--tag') + 1] for c in uploads], ['next'])
        self.assertEqual(self.channels, {p: {'latest': '2.0.12', 'next': self.version} for p in pipeline.SETTINGS['packages']})
        self.assertEqual(result['channel'], 'next')

    def test_nothing_to_upload_still_repairs_channels_and_keeps_newer_next(self):
        plan = self.evidence()
        self.published = {p: self.metadata(p) for p in pipeline.SETTINGS['packages']}
        self.channels['@minigraf/wasi']['next'] = '3.0.0-beta'
        result = self.publish(plan)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(all(c[:3] == ['npm', 'dist-tag', 'add'] for c in self.calls))
        self.assertEqual(self.channels['@minigraf/wasi']['next'], '3.0.0-beta')
        self.assertEqual(result['disagreements']['next']['@minigraf/wasi'], '3.0.0-beta')
        self.assertEqual(result['disagreements']['next']['@minigraf/browser'], '3.0.0-alpha')

    def test_conflict_in_last_package_prevents_all_uploads_and_channel_writes(self):
        plan = self.evidence()
        self.published['@minigraf/wasi'] = dict(self.metadata('@minigraf/wasi'), dist={'shasum': 'f' * 40})
        with self.assertRaisesRegex(release.ReleaseError, 'recovery-conflict.*minigraf'):
            self.publish(plan)
        self.assertEqual(self.calls, [])

    def test_competitors_reread_next_and_latest_inside_each_serialized_call(self):
        for old, newer, channel in [('3.0.0-alpha', '3.0.0-beta', 'next'), ('3.0.0', '3.1.0', 'latest')]:
            with self.subTest(channel=channel):
                for path in self.root.glob('*.tgz'):
                    path.unlink()
                self.version = old
                plan = self.evidence()
                self.published = {p: self.metadata(p) for p in pipeline.SETTINGS['packages']}
                self.publish(plan)
                self.calls.clear()
                self.channels = {p: {'latest': '2.0.12', channel: newer} for p in pipeline.SETTINGS['packages']}
                self.publish(plan)
                self.assertEqual(self.calls, [])
                self.assertEqual({tags[channel] for tags in self.channels.values()}, {newer})

    def test_interrupted_publish_records_partial_channel_disagreement(self):
        plan = self.evidence()
        def interrupted(args, **kwargs):
            if len(self.calls) == 1:
                raise subprocess.CalledProcessError(1, args)
            return self.run_command(args, **kwargs)
        summary = self.root / 'summary'
        with patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(summary)}), \
                patch('urllib.request.urlopen', side_effect=self.response), \
                patch('subprocess.run', side_effect=interrupted):
            with self.assertRaises(subprocess.CalledProcessError):
                pipeline.publish_release(plan, self.root / 'attempt')
        result = json.loads((self.root / 'attempt/npm.json').read_text())
        self.assertEqual(result['result'], 'failure')
        self.assertEqual(result['disagreements']['next']['@minigraf/browser'], '3.0.0-alpha')
        self.assertIsNone(result['disagreements']['next']['@minigraf/wasi'])
        self.assertIn('failure', summary.read_text())

    def test_partial_stable_release_selects_maintenance_for_every_package(self):
        self.version = '2.0.13'
        plan = self.evidence()
        self.channels['@minigraf/wasi']['latest'] = '3.0.0'
        before = {name: tags.copy() for name, tags in self.channels.items()}
        result = self.publish(plan)
        self.assertEqual(result['channel'], 'maintenance-v2')
        self.assertEqual(self.channels, {name: dict(tags, **{'maintenance-v2': '2.0.13'})
                                        for name, tags in before.items()})
        self.assertEqual([c[c.index('--tag') + 1] for c in self.calls],
                         ['maintenance-v2'] * len(pipeline.SETTINGS['packages']))

    def test_missing_older_package_uses_holding_tag_and_preserves_newer_channel(self):
        for version, channel, newer in [('3.0.0-alpha', 'next', '3.0.0-beta'),
                                        ('3.0.0', 'latest', '3.1.0'),
                                        ('2.0.13', 'maintenance-v2', '2.0.14')]:
            with self.subTest(channel=channel):
                for path in self.root.glob('*.tgz'):
                    path.unlink()
                self.version = version
                plan = self.evidence()
                self.calls.clear()
                self.published = {p: self.metadata(p) for p in pipeline.SETTINGS['packages'] if p != '@minigraf/wasi'}
                self.channels = {p: {'latest': '3.0.0' if version == '2.0.13' else '2.0.12'}
                                 for p in pipeline.SETTINGS['packages']}
                self.channels['@minigraf/wasi'][channel] = newer
                result = self.publish(plan)
                self.assertEqual(result['uploaded'], ['@minigraf/wasi'])
                self.assertEqual(self.calls[0][self.calls[0].index('--tag') + 1], 'release-' + version)
                self.assertEqual(self.channels['@minigraf/wasi'][channel], newer)
                self.assertEqual(self.channels['@minigraf/wasi']['release-' + version], version)
                self.assertEqual({p: tags[channel] for p, tags in self.channels.items()},
                                 {p: newer if p == '@minigraf/wasi' else version for p in pipeline.SETTINGS['packages']})
                self.assertEqual(result['disagreements'][channel]['@minigraf/wasi'], newer)
                self.calls.clear()
                self.publish(plan)
                self.assertEqual(self.calls, [])

    def test_dist_tag_permission_failure_names_package_tag_and_required_permission(self):
        plan = self.evidence()
        self.published = {p: self.metadata(p) for p in pipeline.SETTINGS['packages']}
        denied = pipeline.SETTINGS['packages'][0]
        for name in self.channels:
            if name != denied:
                self.channels[name]['next'] = self.version
        before = {name: tags.copy() for name, tags in self.channels.items()}
        def forbidden(args, **kwargs):
            raise subprocess.CalledProcessError(1, args, stderr='E403 trusted publisher cannot manage dist-tags')
        with patch('urllib.request.urlopen', side_effect=self.response), patch('subprocess.run', side_effect=forbidden):
            with self.assertRaisesRegex(release.ReleaseError, denied + '.*next.*Allow npm dist-tag'):
                pipeline.publish_release(plan, self.root / 'denied')
        self.assertEqual(self.channels, before)
        self.assertEqual(json.loads((self.root / 'denied/npm.json').read_text())['result'], 'failure')

    def test_first_stable_and_pre_v3_maintenance_use_latest_for_the_whole_set(self):
        for version in ['2.0.13', '3.0.0']:
            with self.subTest(version=version):
                for path in self.root.glob('*.tgz'):
                    path.unlink()
                self.version = version
                plan = self.evidence()
                self.calls.clear()
                self.published.clear()
                self.channels = {p: {'latest': '2.0.12'} for p in pipeline.SETTINGS['packages']}
                result = self.publish(plan)
                self.assertEqual(result['channel'], 'latest')
                self.assertEqual(self.channels, {p: {'latest': version} for p in pipeline.SETTINGS['packages']})


class Planning(unittest.TestCase):
    def setUp(self):
        self.env = dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REPOSITORY='owner/repo',
                        GITHUB_WORKFLOW_REF='owner/repo/.github/workflows/release.yml@refs/heads/feature',
                        GITHUB_WORKFLOW_SHA='a' * 40, GITHUB_RUN_ID='123', GITHUB_RUN_ATTEMPT='1')

    def test_invalid_version_fails_before_any_network_access(self):
        with patch('urllib.request.urlopen', side_effect=AssertionError('network called')):
            with self.assertRaisesRegex(release.ReleaseError, 'v4.0.0'):
                pipeline.plan_release({'inputs': {'version': 'v4.0.0'}}, self.env)

    def test_cli_rejects_invalid_dispatch_before_source_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            event = Path(tmp) / 'event.json'
            event.write_text('{"inputs":{"version":"v4.0.0"}}')
            result = subprocess.run([sys.executable, str(Path(pipeline.__file__).resolve()), 'plan'],
                                    cwd=tmp, env=dict(os.environ, **self.env, GITHUB_EVENT_PATH=str(event)),
                                    text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('v4.0.0', result.stderr)
            self.assertFalse((Path(tmp) / 'prepared').exists())

    def test_feature_branch_rehearsal_routes_alias_and_reports_existing_tag(self):
        responses = [dict(default_branch='main'), {'object': {'sha': 'c' * 40, 'type': 'commit'}},
                     {'object': {'sha': 'b' * 40}}]
        def response(request, **kwargs):
            return io.BytesIO(json.dumps(responses.pop(0)).encode())
        event = {'inputs': {'version': 'v3.0.0-alpha', 'rehearsal': 'true', 'source_alias': 'v3', 'candidate': 'd' * 40}}
        with patch('urllib.request.urlopen', side_effect=response):
            result = pipeline.plan_release(event, self.env)
        self.assertEqual((result['source_branch'], result['write_target'], result['production_decision'], result['resume']),
                         ('v3', 'v3', 'resume', False))
        self.assertEqual(result['source_sha'], 'b' * 40)

    def test_repository_dispatch_cannot_enable_rehearsal(self):
        event = {'client_payload': {'version': 'v3.0.0-alpha', 'rehearsal': True}}
        env = dict(self.env, GITHUB_EVENT_NAME='repository_dispatch')
        with patch('urllib.request.urlopen', return_value=io.BytesIO(b'{"default_branch":"main"}')):
            with self.assertRaisesRegex(release.ReleaseError, 'default workflow'):
                pipeline.plan_release(event, env)

    def test_recovery_conflict_retains_reporting_outputs(self):
        for tag_type in ['commit', 'tag']:
            with self.subTest(tag_type=tag_type), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / 'output'
                output.touch()
                env = dict(self.env, GITHUB_OUTPUT=str(output),
                           GITHUB_WORKFLOW_REF='owner/repo/.github/workflows/release.yml@refs/heads/main')
                responses = {
                    '/repos/owner/repo': {'default_branch': 'main'},
                    '/repos/owner/repo/git/ref/heads/main': {'object': {'sha': 'b' * 40}},
                    '/repos/owner/repo/git/ref/tags/v3.0.0-alpha': {'object': {'sha': 'c' * 40, 'type': tag_type}},
                    '/repos/owner/repo/git/tags/' + 'c' * 40: {'message': 'invalid pointer', 'object': {'type': 'commit'}},
                }
                def response(request, **kwargs):
                    from urllib.parse import urlparse
                    return io.BytesIO(json.dumps(responses[urlparse(request.full_url).path]).encode())
                with patch.dict(os.environ, env), patch('urllib.request.urlopen', side_effect=response):
                    with self.assertRaisesRegex(release.ReleaseError, 'recovery-conflict'):
                        pipeline.plan_release({'inputs': {'version': 'v3.0.0-alpha'}}, env)
                self.assertEqual(dict(line.split('=', 1) for line in output.read_text().splitlines()),
                                 {'tag': 'v3.0.0-alpha', 'semver': '3.0.0-alpha', 'rehearsal': 'false', 'resume': 'true'})


class FailureReporting(unittest.TestCase):
    def test_report_condition_only_covers_possible_publication(self):
        workflow = Path(__file__).with_name('workflows').joinpath('release.yml').read_text()
        report = workflow.split('\n  report:\n', 1)[1]
        condition = report.split('    if:', 1)[1].split('    runs-on:', 1)[0].strip()
        condition = condition.removeprefix('>').strip().replace('&&', ' and ').replace('||', ' or ')
        condition = re.sub(r'needs\.([\w-]+)\.(outputs\.[\w-]+|result)',
                           lambda m: 'values[' + repr(m[0]) + ']', condition)
        jobs = ['prepare', 'test', 'seal', 'tag', 'publish', 'verify-published']
        for rehearsal in ['true', 'false', '']:
            for resume in ['true', 'false', '']:
                for failed in [None, *jobs]:
                    with self.subTest(rehearsal=rehearsal, resume=resume, failed=failed):
                        values = {f'needs.{job}.result': 'failure' if job == failed else 'skipped' for job in jobs}
                        if failed != 'prepare':
                            values['needs.prepare.result'] = 'success'
                        values.update({'needs.prepare.outputs.rehearsal': rehearsal,
                                       'needs.prepare.outputs.resume': resume})
                        actual = eval(' '.join(condition.split()), {'__builtins__': {}},
                                      {'values': values, 'failure': lambda: failed is not None})
                        expected = (failed is not None and rehearsal == 'false'
                                    and (resume == 'true' or failed in ['publish', 'verify-published']))
                        self.assertEqual(actual, expected)


class EvidenceRecovery(unittest.TestCase):
    def fixture(self):
        from test_release import Recovery
        fixture = Recovery()
        fixture.setUp()
        identity = dict(fixture.identity, artifacts={'one.tgz': hashlib.sha256(b'wheel').hexdigest()})
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as out:
            out.writestr('release.json', json.dumps(identity))
            out.writestr('dist/one.tgz', b'wheel')
        digest = hashlib.sha256(archive.getvalue()).hexdigest()
        pointer = {'identity': identity, 'artifact_id': 99, 'artifact_digest': digest, 'prepared_sha': 'c' * 40}
        artifact = dict(fixture.artifact, digest='sha256:' + digest)
        responses = {
            '/repos/owner/repo/actions/workflows/release.yml': {'id': 5},
            '/repos/owner/repo/actions/runs/123': fixture.run,
            '/repos/owner/repo/actions/artifacts/99': artifact,
            '/repos/owner/repo/actions/runs/123/attempts/1/jobs?per_page=100&page=1': {'jobs': fixture.jobs},
            '/repos/owner/repo/actions/artifacts/99/zip': archive.getvalue(),
        }
        return pointer, responses

    def test_restore_authenticates_then_checks_original_bytes(self):
        pointer, responses = self.fixture()
        def response(request, **kwargs):
            value = responses[request.full_url.removeprefix('https://api.github.com')]
            return io.BytesIO(value if isinstance(value, bytes) else json.dumps(value).encode())
        with tempfile.TemporaryDirectory() as tmp, patch('urllib.request.urlopen', side_effect=response):
            root = Path(tmp)
            result = pipeline.restore(pointer, 'owner/repo', 'main', root)
            self.assertEqual(result, pointer['identity'])
            self.assertEqual((root / 'dist/one.tgz').read_bytes(), b'wheel')

    def test_forged_run_never_downloads_or_restores_archive(self):
        pointer, responses = self.fixture()
        responses['/repos/owner/repo/actions/runs/123']['event'] = 'pull_request'
        del responses['/repos/owner/repo/actions/artifacts/99/zip']
        def response(request, **kwargs):
            return io.BytesIO(json.dumps(responses[request.full_url.removeprefix('https://api.github.com')]).encode())
        with tempfile.TemporaryDirectory() as tmp, patch('urllib.request.urlopen', side_effect=response):
            with self.assertRaisesRegex(release.ReleaseError, 'recovery-conflict'):
                pipeline.restore(pointer, 'owner/repo', 'main', Path(tmp))
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_expired_unavailable_and_changed_originals_fail_closed(self):
        for change in ['expired', 'missing', 'changed']:
            pointer, responses = self.fixture()
            if change == 'expired':
                responses['/repos/owner/repo/actions/artifacts/99']['expired'] = True
            elif change == 'changed':
                responses['/repos/owner/repo/actions/artifacts/99/zip'] = b'changed'
            def response(request, **kwargs):
                path = request.full_url.removeprefix('https://api.github.com')
                if change == 'missing' and path.endswith('/zip'):
                    from urllib.error import HTTPError
                    raise HTTPError(request.full_url, 410, 'expired', {}, None)
                value = responses[path]
                return io.BytesIO(value if isinstance(value, bytes) else json.dumps(value).encode())
            with self.subTest(change=change), tempfile.TemporaryDirectory() as tmp, patch('urllib.request.urlopen', side_effect=response):
                with self.assertRaisesRegex(release.ReleaseError, 'recovery-conflict'):
                    pipeline.restore(pointer, 'owner/repo', 'main', Path(tmp))


class CargoResolution(unittest.TestCase):
    def test_unplanned_guard_accepts_both_source_lines(self):
        from test_release import lock_fixture, graph_fixture
        sha = '38b10383d6c94c1ae39091ef34e75f68d3d8c76f'
        git_source = f'git+{pipeline.SETTINGS["core_url"]}?rev={sha}#{sha}'
        cases = [
            ('"2.0.12"', '2.0.12', release.CRATES_IO, 'registry'),
            ('{version = "2.0.12"}', '2.0.13', release.CRATES_IO, 'registry'),
            (f'{{git = "{pipeline.SETTINGS["core_url"]}", rev = "{sha}"}}', '2.0.5', git_source, 'candidate'),
        ]
        for declaration, version, source, kind in cases:
            with self.subTest(declaration=declaration), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'Cargo.toml').write_text('[dependencies]\nminigraf = ' + declaration + '\n')
                (root / 'Cargo.lock').write_text(lock_fixture(version, source))
                graph = graph_fixture()
                graph['packages'][0].update(version=version, source=source)
                with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, json.dumps(graph))):
                    result = pipeline.check_source(root, 'x86_64-unknown-linux-gnu')
                self.assertEqual(result, dict(version=version, source=source, kind=kind, features=['default'],
                                              **({'git_sha': sha} if kind == 'candidate' else {'checksum': 'a' * 64})))

    def test_unplanned_guard_rejects_wrong_sources_and_inexact_git(self):
        from test_release import lock_fixture, graph_fixture
        sha = 'b' * 40
        url = pipeline.SETTINGS['core_url']
        cases = [
            ('"2.0.12"', f'git+{url}?rev={sha}#{sha}'),
            ('{version = "2.0.12", path = "../core"}', None),
            ('{version = "2.0.12", registry = "private"}', release.CRATES_IO),
            (f'{{git = "{url}", rev = "{sha}"}}', f'git+{url}?rev={sha}#' + 'c' * 40),
            (f'{{git = "{url}", branch = "v3"}}', f'git+{url}?branch=v3#{sha}'),
            (f'{{git = "{url}", rev = "bbbbbbb"}}', f'git+{url}?rev=bbbbbbb#{sha}'),
        ]
        for declaration, source in cases:
            with self.subTest(declaration=declaration), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'Cargo.toml').write_text('[dependencies]\nminigraf = ' + declaration + '\n')
                lock = lock_fixture('2.0.12', source or release.CRATES_IO)
                if source is None:
                    lock = lock.replace(f'source = "{release.CRATES_IO}"\n', '')
                (root / 'Cargo.lock').write_text(lock)
                graph = graph_fixture()
                graph['packages'][0].update(version='2.0.12', source=source)
                with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, json.dumps(graph))):
                    with self.assertRaisesRegex(release.ReleaseError, 'minigraf'):
                        pipeline.check_source(root, 'x86_64-unknown-linux-gnu')

    def test_release_plan_still_requires_exact_registry_declaration(self):
        from test_release import lock_fixture, graph_fixture
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'Cargo.toml').write_text('[dependencies]\nminigraf = "3.0.0-alpha"\n')
            (root / 'Cargo.lock').write_text(lock_fixture())
            for rehearsal in [False, True]:
                with self.subTest(rehearsal=rehearsal):
                    with patch('subprocess.run', return_value=subprocess.CompletedProcess([], 0, json.dumps(graph_fixture()))):
                        with self.assertRaisesRegex(release.ReleaseError, 'exactly crates.io'):
                            pipeline.check_source(root, 'x86_64-unknown-linux-gnu',
                                                  {'semver': '3.0.0-alpha', 'candidate': '', 'rehearsal': rehearsal})

    def test_graph_uses_locked_target_filtered_metadata(self):
        from test_release import lock_fixture, graph_fixture
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'Cargo.toml').write_text('[dependencies]\nminigraf = "=3.0.0-alpha"\n')
            (root / 'Cargo.lock').write_text(lock_fixture())
            calls = []
            def run(args, **kwargs):
                calls.append(args)
                return subprocess.CompletedProcess(args, 0, json.dumps(graph_fixture()))
            with patch('subprocess.run', side_effect=run):
                result = pipeline.check_source(root, 'x86_64-unknown-linux-gnu', {'semver': '3.0.0-alpha', 'candidate': ''})
            self.assertEqual(calls, [['cargo', 'metadata', '--locked', '--format-version', '1',
                                     '--filter-platform', 'x86_64-unknown-linux-gnu']])
            self.assertEqual(result['features'], ['default'])

    def test_registry_wait_requires_exact_unyanked_sparse_index_entry(self):
        bodies = [b'{"vers":"3.0.0-alpha2","yanked":false}\n',
                  b'{"vers":"3.0.0-alpha","yanked":true}\n',
                  b'{"vers":"3.0.0-alpha","yanked":false}\n']
        sleeps = []
        with patch('urllib.request.urlopen', side_effect=lambda *a, **k: io.BytesIO(bodies.pop(0))), patch('time.sleep', side_effect=sleeps.append):
            pipeline.wait_registry('3.0.0-alpha', attempts=3)
        self.assertEqual(sleeps, [15, 15])
        with patch('urllib.request.urlopen', return_value=io.BytesIO(b'{"vers":"3.0.0-alpha","yanked":true}\n')):
            with self.assertRaisesRegex(release.ReleaseError, '3.0.0-alpha'):
                pipeline.wait_registry('3.0.0-alpha', attempts=1)


class Publication(unittest.TestCase):
    def test_atomic_tag_and_branch_push_follows_saved_evidence(self):
        plan = dict(release.version('v2.0.13'), rehearsal=False, resume=False,
                    repository='owner/repo', source_sha='a' * 40, prepared_sha='c' * 40,
                    source_branch='v2.x', write_target='v2.x', pointer={'artifact_id': 99})
        calls = []
        def run(args, **kwargs):
            calls.append(args)
            output = ('a' * 40 + '\trefs/heads/v2.x\n') if args[:2] == ['git', 'ls-remote'] else ''
            return subprocess.CompletedProcess(args, 0, output)
        from urllib.error import HTTPError
        with tempfile.TemporaryDirectory() as tmp, patch('subprocess.run', side_effect=run):
            with patch('urllib.request.urlopen', side_effect=HTTPError('url', 404, 'missing', {}, None)):
                pipeline.tag_release(plan, Path(tmp))
        pushes = [args for args in calls if args[:2] == ['git', 'push']]
        self.assertEqual(pushes, [['git', 'push', '--atomic', 'origin',
                                 'c' * 40 + ':refs/heads/v2.x', 'refs/tags/v2.0.13:refs/tags/v2.0.13']])
        self.assertFalse(any('--force' in args for args in calls))

    def test_advanced_source_branch_prevents_public_tag(self):
        plan = dict(release.version('v2.0.13'), rehearsal=False, resume=False,
                    repository='owner/repo', source_sha='a' * 40, prepared_sha='c' * 40,
                    source_branch='v2.x', write_target='v2.x', pointer={'artifact_id': 99})
        calls = []
        def run(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, 'b' * 40 + '\trefs/heads/v2.x\n')
        from urllib.error import HTTPError
        with tempfile.TemporaryDirectory() as tmp, patch('subprocess.run', side_effect=run):
            with patch('urllib.request.urlopen', side_effect=HTTPError('url', 404, 'missing', {}, None)):
                with self.assertRaisesRegex(release.ReleaseError, 'v2.x'):
                    pipeline.tag_release(plan, Path(tmp))
        self.assertFalse(any(args[:2] == ['git', 'push'] for args in calls))


class WasmArtifacts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def tarballs(self, version='3.0.0-alpha'):
        for name in ['@minigraf/browser', '@minigraf/wasi']:
            package = {'name': name, 'version': version}
            files = ['README.md', 'LICENSE-MIT', 'LICENSE-APACHE']
            if name.endswith('/browser'):
                files += ['minigraf_wasm.js', 'minigraf_wasm.d.ts', 'minigraf_wasm_bg.wasm']
            else:
                files += ['index.js', 'index.d.ts', 'minigraf-wasi.wasm']
                package['minigrafCoreSha'] = 'd' * 40
            entries = {f'package/{file}': b'fixture' for file in files}
            entries['package/package.json'] = json.dumps(package).encode()
            path = self.root / (name.replace('@', '').replace('/', '-') + '-' + version + '.tgz')
            with tarfile.open(path, 'w:gz') as archive:
                for key, data in entries.items():
                    info = tarfile.TarInfo(key); info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
        return self.root

    def test_two_packages_require_exact_names_versions_files_and_wasi_sha(self):
        self.tarballs()
        result = pipeline.check_tarballs(self.root, '3.0.0-alpha', 'd' * 40)
        self.assertEqual(sorted(result), ['@minigraf/browser', '@minigraf/wasi'])
        with self.assertRaisesRegex(release.ReleaseError, 'core SHA'):
            pipeline.check_tarballs(self.root, '3.0.0-alpha', 'e' * 40)
        with self.assertRaisesRegex(release.ReleaseError, 'version'):
            pipeline.check_tarballs(self.root, '3.0.0-beta')
        (self.root / 'minigraf-browser-3.0.0-alpha.tgz').unlink()
        with self.assertRaisesRegex(release.ReleaseError, 'package set'):
            pipeline.check_tarballs(self.root, '3.0.0-alpha')

    def test_missing_browser_binary_is_rejected(self):
        self.tarballs()
        path = self.root / 'minigraf-browser-3.0.0-alpha.tgz'
        with tarfile.open(path) as archive:
            entries = [(m, archive.extractfile(m).read()) for m in archive if not m.name.endswith('.wasm')]
        with tarfile.open(path, 'w:gz') as archive:
            for info, data in entries:
                archive.addfile(info, io.BytesIO(data))
        with self.assertRaisesRegex(release.ReleaseError, 'minigraf_wasm_bg.wasm'):
            pipeline.check_tarballs(self.root, '3.0.0-alpha')

    def test_browser_stamp_is_truthful_for_each_source_and_placeholder(self):
        for line in [2, 3]:
            with self.subTest(line=line), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source_fixture(root, line)
                storage.write_json(root / 'pkg/package.json', {'name': 'minigraf-wasm', 'version': '1.1.1', 'files': ['minigraf_wasm_bg.wasm']})
                pipeline.stamp_package(root, 'browser', '0.0.0-ci')
                pkg = json.loads((root / 'pkg/package.json').read_text())
                self.assertEqual((pkg['name'], pkg['version']), ('@minigraf/browser', '0.0.0-ci'))
                self.assertEqual('OPFS' in pkg['description'], line == 3)
                self.assertEqual(pkg['files'], ['minigraf_wasm_bg.wasm', 'LICENSE-MIT', 'LICENSE-APACHE'])

    def test_wasi_stamp_records_exact_core_sha_in_package(self):
        storage.write_json(self.root / 'wasi-pkg/package.json', {'name': '@minigraf/wasi', 'files': []})
        pipeline.stamp_package(self.root, 'wasi', '3.0.0-alpha', 'd' * 40)
        pkg = json.loads((self.root / 'wasi-pkg/package.json').read_text())
        self.assertEqual((pkg['version'], pkg['minigrafCoreSha']), ('3.0.0-alpha', 'd' * 40))
        with self.assertRaisesRegex(release.ReleaseError, 'SHA'):
            pipeline.stamp_package(self.root, 'wasi', '3.0.0-alpha', 'v3')

    def test_stamp_readme_preserves_quickstarts_and_restores_stable_install(self):
        repo = Path(__file__).resolve().parent.parent
        shutil.copy2(repo / 'README.md', self.root / 'README.md')
        for tag in ['v3.0.0-alpha', 'v3.0.0']:
            pipeline.stamp_readme(self.root, release.version(tag))
            text = (self.root / 'README.md').read_text()
            suffix = '@3.0.0-alpha' if tag.endswith('alpha') else ''
            for name in ['browser', 'wasi']:
                self.assertIn(f'`npm install @minigraf/{name}{suffix}`', text)
            for file, heading in [('browser/quickstart.js', '## Browser (`@minigraf/browser`)'),
                                  ('browser/opfs-example-worker.js', '### OPFS worker'),
                                  ('wasi/repl.mjs', '## WASI (`@minigraf/wasi`)')]:
                subprocess.run([sys.executable, '-I', str(repo / 'consumer-test/readme_sync.py'),
                                str(self.root / 'README.md'), str(repo / 'consumer-test' / file), heading],
                               check=True, capture_output=True)


def source_fixture(root, line):
    files = {'consumer-test/browser/contract.js': 'mem.prepare(query)' if line == 3 else 'BrowserDb.open(name)',
             'consumer-test/browser/driver.mjs': 'const engines = { chromium, firefox, webkit };' if line == 3 else 'const browser = await chromium.launch();',
             'consumer-test/run.sh': '', 'Cargo.lock': 'lock'}
    if line == 3:
        for name in ['opfs-example-worker.js', 'opfs.html', 'opfs.js', 'opfs-worker.js', 'incoming-refs.ts', 'incoming-refs.js']:
            files['consumer-test/browser/' + name] = ''
    for name, text in files.items():
        path = root / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_text(text)


class WasmSource(unittest.TestCase):
    def test_matrix_retains_all_v3_engines_and_only_actual_v2_chromium(self):
        for line, engines in [(2, ['chromium']), (3, ['chromium', 'firefox', 'webkit', 'webkit'])]:
            with self.subTest(line=line), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp); source_fixture(root, line)
                matrix = pipeline.consumer_matrix(root)['include']
                self.assertEqual([leg['browser'] for leg in matrix if leg['package'] == 'browser'], engines)
                self.assertEqual([leg['os'] for leg in matrix if leg['package'] == 'wasi'],
                                 ['ubuntu-latest', 'macos-15', 'windows-latest'])
                self.assertEqual(len({leg['leg'] for leg in matrix}), 4 if line == 2 else 7)

    def test_missing_opfs_types_or_engine_driver_fails_v3_selection(self):
        for missing in ['opfs-example-worker.js', 'opfs.html', 'incoming-refs.ts', 'driver.mjs']:
            with self.subTest(missing=missing), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp); source_fixture(root, 3)
                (root / 'consumer-test/browser' / missing).unlink()
                with self.assertRaisesRegex(release.ReleaseError, '3.x'):
                    pipeline.consumer_matrix(root)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); source_fixture(root, 3)
            (root / 'consumer-test/browser/driver.mjs').write_text('const browser = await chromium.launch();')
            with self.assertRaisesRegex(release.ReleaseError, 'engines'):
                pipeline.consumer_matrix(root)

    def test_workflow_source_keeps_its_v3_consumer_checks(self):
        root = Path(__file__).resolve().parent.parent
        self.assertEqual(pipeline.source_line(root), 3)

    def test_consumer_rejects_false_engine_coverage_and_records_actual_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); source_fixture(root, 3)
            for actual in ['firefox', 'chromium', '']:
                calls = []
                def run(args, **kwargs):
                    calls.append(args)
                    return subprocess.CompletedProcess(args, 0, 'c' * 40 if args[0] == 'git' else f'browser: {actual} 140\nok: contract')
                receipt = root / 'receipt.json'
                with patch('subprocess.run', side_effect=run):
                    if actual == 'firefox':
                        pipeline.consumer(root, 'local', root / 'dist', '0.0.0-ci', 'browser-ubuntu-24.04-firefox', receipt)
                    else:
                        with self.assertRaisesRegex(release.ReleaseError, 'engine'):
                            pipeline.consumer(root, 'local', root / 'dist', '0.0.0-ci', 'browser-ubuntu-24.04-firefox', receipt)
                value = json.loads(receipt.read_text())
                self.assertEqual(value['result'], 'success' if actual == 'firefox' else 'failure')
                self.assertEqual(value['browser'], actual)
                self.assertEqual(calls[1], ['bash', 'consumer-test/run.sh', 'browser', 'local', str(root / 'dist'), '0.0.0-ci'])

    def test_locked_build_fails_on_lock_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); source_fixture(root, 2)
            def run(args, **kwargs):
                (root / 'Cargo.lock').write_text('changed')
                return subprocess.CompletedProcess(args, 0, '')
            with patch('subprocess.run', side_effect=run), self.assertRaisesRegex(release.ReleaseError, 'Cargo.lock'):
                pipeline.locked_commands(root, [['cargo', 'build', '--locked']])


class WasiCore(unittest.TestCase):
    def test_core_source_comes_from_pinned_revision_or_peeled_tag_not_moving_branch(self):
        candidate = {'kind': 'candidate', 'git_sha': 'd' * 40, 'version': '2.0.5'}
        with patch('urllib.request.urlopen', side_effect=AssertionError('candidate needs no tag lookup')):
            self.assertEqual(pipeline.core_sha(candidate), 'd' * 40)
        responses = [dict(object=dict(type='tag', sha='a' * 40)), dict(object=dict(type='commit', sha='b' * 40))]
        urls = []
        def response(request, **kwargs):
            urls.append(request.full_url)
            return io.BytesIO(json.dumps(responses.pop(0)).encode())
        with patch('urllib.request.urlopen', side_effect=response):
            self.assertEqual(pipeline.core_sha({'kind': 'registry', 'version': '2.0.12'}), 'b' * 40)
        self.assertEqual(urls, ['https://api.github.com/repos/project-minigraf/minigraf/git/ref/tags/v2.0.12',
                                'https://api.github.com/repos/project-minigraf/minigraf/git/tags/' + 'a' * 40])
        with patch('urllib.request.urlopen', side_effect=HTTPError('url', 404, 'absent', {}, None)):
            with self.assertRaisesRegex(release.ReleaseError, '404'):
                pipeline.core_sha({'kind': 'registry', 'version': '2.0.12'})

    def test_wrong_checkout_version_and_features_fail_before_wasi_build(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / 'Cargo.lock').write_text('lock')
            expected = dict(wasi_core_sha='d' * 40, dependency={'version': '2.0.5'})
            graph = {'packages': [{'id': 'core', 'name': 'minigraf', 'version': '2.0.5', 'source': None,
                                  'features': {'default': []}}],
                     'resolve': {'root': 'core', 'nodes': [{'id': 'core', 'features': ['default']}]}}
            for change in ['none', 'sha', 'version', 'features']:
                value = json.loads(json.dumps(graph))
                if change == 'version': value['packages'][0]['version'] = '3.0.0-alpha'
                if change == 'features': value['resolve']['nodes'][0]['features'] = ['browser', 'default']
                def run(args, **kwargs):
                    result = ('e' if change == 'sha' else 'd') * 40 if args[0] == 'git' else json.dumps(value)
                    return subprocess.CompletedProcess(args, 0, result)
                with self.subTest(change=change), patch('subprocess.run', side_effect=run):
                    if change == 'none':
                        result = pipeline.check_core(root, expected)
                        self.assertEqual(result['features'], ['default'])
                        self.assertEqual(result['sha'], 'd' * 40)
                    else:
                        with self.assertRaisesRegex(release.ReleaseError, 'WASI core'):
                            pipeline.check_core(root, expected)

class WasmEvidence(unittest.TestCase):
    def test_seal_requires_both_graphs_all_engines_and_original_tarballs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = WasmArtifacts(); fixture.root = root
            fixture.tarballs()
            artifacts = storage.digests(root, '*.tgz')
            plan = dict(release.version('v3.0.0-alpha'), source_line=3, prepared_sha='c' * 40,
                        wasi_core_sha='d' * 40, dependency={'features': ['browser', 'default'], 'version': '2.0.5'})
            storage.write_json(root / 'provenance-browser.json', dict(prepared_sha='c' * 40, dependency=plan['dependency']))
            (root / 'wasi-Cargo.lock').write_bytes(b'core-lock')
            wasi = dict(sha='d' * 40, version='2.0.5', features=['default'], target='wasm32-wasip1',
                        lock_digest=hashlib.sha256(b'core-lock').hexdigest())
            storage.write_json(root / 'provenance-wasi.json', wasi)
            legs = [('browser-ubuntu-24.04-chromium', 'chromium'), ('browser-ubuntu-24.04-firefox', 'firefox'),
                    ('browser-ubuntu-24.04-webkit', 'webkit'), ('browser-macos-15-webkit', 'webkit'),
                    ('wasi-ubuntu-latest', ''), ('wasi-macos-15', ''), ('wasi-windows-latest', '')]
            for leg, engine in legs:
                storage.write_json(root / 'receipts' / f'consumer-{leg}.json', dict(leg=leg, result='success',
                    mode='local', version='3.0.0-alpha', prepared_sha='c' * 40, artifacts=artifacts, browser=engine))
            result = pipeline.seal(plan, root, root / 'receipts')
            self.assertEqual(result['wasi_dependency'], wasi)
            (root / 'wasi-Cargo.lock').write_bytes(b'changed')
            with self.assertRaisesRegex(release.ReleaseError, 'WASI.*lock'):
                pipeline.seal(plan, root, root / 'receipts')
            (root / 'wasi-Cargo.lock').write_bytes(b'core-lock')
            self.assertEqual(result['consumers'], {leg: 'success' for leg, _ in legs})
            receipt = root / 'receipts/consumer-browser-ubuntu-24.04-firefox.json'
            value = json.loads(receipt.read_text()); value['browser'] = 'chromium'; storage.write_json(receipt, value)
            with self.assertRaisesRegex(release.ReleaseError, 'firefox'):
                pipeline.seal(plan, root, root / 'receipts')
            receipt.unlink()
            with self.assertRaisesRegex(release.ReleaseError, 'missing tested evidence.*firefox'):
                pipeline.seal(plan, root, root / 'receipts')
            storage.write_json(root / 'provenance-wasi.json', dict(wasi, sha='f' * 40))
            with self.assertRaisesRegex(release.ReleaseError, 'WASI provenance'):
                pipeline.seal(plan, root, root / 'receipts')

    def test_preparation_preserves_browser_and_records_registry_or_candidate_core(self):
        from test_release import graph_fixture, lock_fixture
        for candidate in ['', 'd' * 40]:
            with self.subTest(candidate=candidate), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp); source_fixture(root, 3 if candidate else 2)
                (root / 'Cargo.toml').write_text('[dependencies]\nminigraf = {git="old", rev="old", features=["browser"]}\n')
                (root / 'README.md').write_text('`npm install @minigraf/browser`\n`npm install @minigraf/wasi`\n')
                version = '2.0.5' if candidate else '2.0.12'
                origin = f'git+{pipeline.SETTINGS["core_url"]}?rev={candidate}#{candidate}' if candidate else release.CRATES_IO
                graph = graph_fixture(features=('browser', 'default'))
                graph['packages'][0]['features']['browser'] = []
                graph['packages'][0].update(version=version, source=origin)
                calls = []
                def run(args, **kwargs):
                    calls.append(args)
                    output, code = '', 0
                    if args[:2] == ['cargo', 'update']:
                        self.assertEqual(args, ['cargo', 'update', '-p', 'minigraf'])
                        (root / 'Cargo.lock').write_text(lock_fixture(version, origin))
                    elif args[:2] == ['cargo', 'metadata']:
                        output = json.dumps(graph)
                    elif args[:2] == ['git', 'rev-parse']:
                        output = 'c' * 40
                    elif args[:3] == ['git', 'bundle', 'create']:
                        Path(args[3]).write_bytes(b'bundle')
                    return subprocess.CompletedProcess(args, code, output)
                def response(request, **kwargs):
                    if request.full_url.startswith('https://index.crates.io'):
                        return io.BytesIO(b'{"vers":"2.0.12","yanked":false}\n')
                    return io.BytesIO(json.dumps(dict(object=dict(type='commit', sha='e' * 40))).encode())
                plan = dict(release.version('v3.0.0-alpha' if candidate else 'v2.0.12'), candidate=candidate,
                            rehearsal=True, resume=False)
                with patch('subprocess.run', side_effect=run), patch('urllib.request.urlopen', side_effect=response):
                    result = pipeline.prepare(plan, root, root / 'prepared')
                self.assertEqual(result['dependency']['features'], ['browser', 'default'])
                self.assertEqual(result['wasi_core_sha'], candidate or 'e' * 40)
                self.assertEqual(result['prepared_sha'], 'c' * 40)
                self.assertEqual(result['source_line'], 3 if candidate else 2)
                self.assertEqual((root / 'prepared/source.bundle').read_bytes(), b'bundle')
                self.assertFalse(any(args[:2] == ['git', 'push'] for args in calls))

    def test_rehearsal_and_advanced_branch_cannot_enter_mutation(self):
        for stage in [pipeline.tag_release, pipeline.publish_release]:
            with tempfile.TemporaryDirectory() as tmp, patch('subprocess.run', side_effect=AssertionError('write')):
                with self.assertRaisesRegex(release.ReleaseError, 'rehearsal'):
                    stage({'rehearsal': True}, Path(tmp))

    def test_materialize_checks_original_sha_and_lock_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); (root / 'Cargo.lock').write_bytes(b'lock')
            storage.write_json(root / 'prepared/plan.json', dict(prepared_sha='c' * 40, lock_digest=storage.sha256(root / 'Cargo.lock')))
            calls = []
            def run(args, **kwargs):
                calls.append(args)
                return subprocess.CompletedProcess(args, 0, 'c' * 40)
            with patch('subprocess.run', side_effect=run):
                pipeline.materialize(root, root / 'prepared')
            self.assertEqual(calls[0], ['git', 'fetch', str(root / 'prepared/source.bundle'), 'HEAD'])
            (root / 'Cargo.lock').write_text('changed')
            with patch('subprocess.run', side_effect=run), self.assertRaisesRegex(release.ReleaseError, 'Cargo.lock'):
                pipeline.materialize(root, root / 'prepared')

class PackageBuild(unittest.TestCase):
    def test_package_pipeline_locks_both_builds_and_packs_recorded_wasi_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); source, core, dist = root / 'source', root / 'core', root / 'dist'
            source_fixture(source, 3)
            core.mkdir(); (core / 'Cargo.lock').write_text('core-lock')
            for name in ['README.md', 'LICENSE-MIT', 'LICENSE-APACHE']:
                (source / name).write_text(name)
            package = source / 'wasi-pkg'; package.mkdir()
            storage.write_json(package / 'package.json', {'name': '@minigraf/wasi', 'files':
                ['index.js', 'index.d.ts', 'README.md', 'minigraf-wasi.wasm']})
            for name in ['index.js', 'index.d.ts', 'README.md']:
                (package / name).write_text(name)
            selection = dict(wasi_core_sha='d' * 40, prepared_sha='c' * 40,
                             dependency={'version': '2.0.5', 'features': ['browser', 'default']})
            graph = {'packages': [{'id': 'core', 'name': 'minigraf', 'version': '2.0.5', 'source': None, 'features': {'default': []}}],
                     'resolve': {'root': 'core', 'nodes': [{'id': 'core', 'features': ['default']}]}}
            calls = []
            def run(args, cwd=None, **kwargs):
                calls.append(args)
                output = ''
                if args[:2] == ['git', 'rev-parse']: output = 'd' * 40
                elif args[:2] == ['cargo', 'metadata']: output = json.dumps(graph)
                elif args[0] == 'wasm-pack':
                    self.assertEqual(args, ['wasm-pack', 'build', '--target', 'web', '--features', 'browser', '--locked'])
                    pkg = source / 'pkg'; pkg.mkdir()
                    storage.write_json(pkg / 'package.json', {'name': 'shim', 'files':
                        ['minigraf_wasm.js', 'minigraf_wasm.d.ts', 'minigraf_wasm_bg.wasm', 'README.md']})
                    for name in ['minigraf_wasm.js', 'minigraf_wasm.d.ts', 'minigraf_wasm_bg.wasm', 'README.md']:
                        (pkg / name).write_bytes(b'browser')
                elif args[:2] == ['cargo', 'build']:
                    self.assertEqual(args, ['cargo', 'build', '--locked', '--target', 'wasm32-wasip1', '--release', '--bin', 'minigraf'])
                    path = root / 'target/wasm32-wasip1/release/minigraf.wasm'
                    path.parent.mkdir(parents=True); path.write_bytes(b'wasi')
                elif args[:2] == ['npm', 'pack']:
                    value = json.loads((cwd / 'package.json').read_text())
                    filename = value['name'].replace('@', '').replace('/', '-') + '-' + value['version'] + '.tgz'
                    with tarfile.open(dist / filename, 'w:gz') as archive:
                        for name in ['package.json', *value['files']]:
                            archive.add(cwd / name, arcname='package/' + name)
                elif args != ['npm', 'test']:
                    raise AssertionError(args)
                return subprocess.CompletedProcess(args, 0, output)
            with patch.dict(os.environ, {'CARGO_TARGET_DIR': str(root / 'target')}), patch('subprocess.run', side_effect=run):
                pipeline.build_packages(source, core, dist, '3.0.0-alpha', selection)
            self.assertEqual(sorted(pipeline.check_tarballs(dist, '3.0.0-alpha', 'd' * 40)), ['@minigraf/browser', '@minigraf/wasi'])
            self.assertEqual((source / 'wasi-pkg/minigraf-wasi.wasm').read_bytes(), b'wasi')
            self.assertEqual((dist / 'wasi-Cargo.lock').read_text(), 'core-lock')
            self.assertEqual(json.loads((dist / 'provenance-wasi.json').read_text())['sha'], 'd' * 40)
            self.assertEqual(json.loads((dist / 'provenance-browser.json').read_text()),
                             {'dependency': selection['dependency'], 'prepared_sha': 'c' * 40})

class BrowserGraph(unittest.TestCase):
    def test_metadata_checks_the_same_enabled_browser_configuration_as_the_build(self):
        from test_release import graph_fixture, lock_fixture
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'Cargo.toml').write_text('[dependencies]\nminigraf = { version="=3.0.0-alpha", features=["browser"] }\n')
            (root / 'Cargo.lock').write_text(lock_fixture())
            graph = graph_fixture(features=('browser', 'default', 'wasm'))
            calls = []
            def run(args, **kwargs):
                calls.append(args)
                return subprocess.CompletedProcess(args, 0, json.dumps(graph))
            with patch('subprocess.run', side_effect=run):
                result = pipeline.check_source(root, 'wasm32-unknown-unknown')
            self.assertEqual(result['features'], ['browser', 'default', 'wasm'])
            self.assertEqual(calls, [['cargo', 'metadata', '--locked', '--format-version', '1',
                                     '--filter-platform', 'wasm32-unknown-unknown', '--features', 'browser']])

class WasiLock(unittest.TestCase):
    def test_untracked_core_lock_is_resolved_once_before_locked_graph_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            graph = {'packages': [{'id': 'core', 'name': 'minigraf', 'version': '2.0.5', 'source': None, 'features': {'default': []}}],
                     'resolve': {'root': 'core', 'nodes': [{'id': 'core', 'features': ['default']}]}}
            calls = []
            def run(args, **kwargs):
                calls.append(args)
                if args[:2] == ['cargo', 'generate-lockfile']:
                    (root / 'Cargo.lock').write_text('resolved-core-lock')
                return subprocess.CompletedProcess(args, 0, 'd' * 40 if args[0] == 'git' else json.dumps(graph))
            with patch('subprocess.run', side_effect=run):
                result = pipeline.check_core(root, dict(wasi_core_sha='d' * 40, dependency={'version':'2.0.5'}))
                pipeline.check_core(root, dict(wasi_core_sha='d' * 40, dependency={'version':'2.0.5'}))
            self.assertEqual(sum(args[:2] == ['cargo', 'generate-lockfile'] for args in calls), 1)
            self.assertEqual(calls[1:3], [['cargo', 'generate-lockfile'],
                ['cargo', 'metadata', '--locked', '--format-version', '1', '--filter-platform', 'wasm32-wasip1']])
            self.assertEqual(result['lock_digest'], hashlib.sha256(b'resolved-core-lock').hexdigest())

class FailedConsumer(unittest.TestCase):
    def test_setup_failure_does_not_claim_chromium_ran_on_v2(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); source_fixture(root, 2)
            def run(args, **kwargs):
                return subprocess.CompletedProcess(args, 0 if args[0] == 'git' else 1,
                                                   'c' * 40 if args[0] == 'git' else 'Failed to install browsers')
            with patch('subprocess.run', side_effect=run), self.assertRaises((release.ReleaseError, subprocess.CalledProcessError)):
                pipeline.consumer(root, 'registry', root / 'dist', '2.0.12', 'browser-ubuntu-24.04-chromium', root / 'receipt.json')
            self.assertEqual(json.loads((root / 'receipt.json').read_text())['browser'], '')


class CrossPlatformExecution(unittest.TestCase):
    def test_windows_commands_use_the_path_selected_executable(self):
        import sys
        for tool in ['python', 'python3', 'bash', 'npm', 'npx', 'cargo', 'rustc', 'git', 'gh', 'maturin']:
            resolved = 'C:/selected tools/' + tool + ('.cmd' if tool in {'npm', 'npx'} else '.exe')
            def spawn(args, **kwargs):
                if args[0] != resolved:
                    raise FileNotFoundError('Windows selected an application-directory or System32 executable')
                return subprocess.CompletedProcess(args, 0, 'selected PATH tool\n')
            with self.subTest(tool=tool), patch.object(sys, 'platform', 'win32'), \
                    patch('shutil.which', return_value=resolved), patch('subprocess.run', side_effect=spawn):
                self.assertEqual(pipeline.command([tool, '--version'], capture=True), 'selected PATH tool')

    def test_missing_windows_tool_fails_before_spawning(self):
        import sys
        with patch.object(sys, 'platform', 'win32'), patch('shutil.which', return_value=None), \
                patch('subprocess.run', side_effect=AssertionError('must not spawn')):
            with self.assertRaisesRegex(pipeline.ReleaseError, 'missing-tool'):
                pipeline.command(['missing-tool'])

    def test_materialize_accepts_git_crlf_but_rejects_content_changes(self):
        import hashlib
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, prepared = root / 'source', root / 'prepared'
            source.mkdir()
            prepared.mkdir()
            text = b'version = 4\n[[package]]\nname = "minigraf"\n'
            plan = dict(prepared_sha='c' * 40, lock_digest=hashlib.sha256(text).hexdigest())
            (prepared / 'plan.json').write_text(json.dumps(plan))
            def spawn(args, **kwargs):
                return subprocess.CompletedProcess(args, 0, 'c' * 40)
            with patch('subprocess.run', side_effect=spawn):
                (source / 'Cargo.lock').write_bytes(text.replace(b'\n', b'\r\n'))
                pipeline.materialize(source, prepared)
                for changed in [text.replace(b'minigraf', b'other'), text + b'\n', text.replace(b'\n', b'\r')]:
                    (source / 'Cargo.lock').write_bytes(changed)
                    with self.assertRaisesRegex(pipeline.ReleaseError, 'Cargo.lock'):
                        pipeline.materialize(source, prepared)


class CheckoutEol(unittest.TestCase):
    def test_workflow_checkout_ignores_runner_git_eol_settings(self):
        import os
        repo = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / 'gitconfig'
            config.write_text('[core]\n    autocrlf = true\n    eol = crlf\n')
            for name in ['ci', 'package', 'release', 'verify-published']:
                text = (repo / f'.github/workflows/{name}.yml').read_text()
                match = re.search(r'^env:\n((?:  .*\n|\n)*)', text, re.MULTILINE)
                settings = dict(line.strip().split(': ', 1) for line in match[1].splitlines()
                                if line.strip().startswith('GIT_CONFIG_')) if match else {}
                env = dict(os.environ, GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM='1',
                           **{key: value.strip("'\"") for key, value in settings.items()})
                for file in ['Cargo.lock', 'README.md', 'consumer-test/run.sh']:
                    with self.subTest(workflow=name, file=file):
                        blob = subprocess.check_output(['git', 'cat-file', 'blob', 'HEAD:' + file], cwd=repo)
                        checkout = subprocess.check_output(['git', 'cat-file', '--filters', 'HEAD:' + file], cwd=repo, env=env)
                        self.assertEqual(checkout, blob)
