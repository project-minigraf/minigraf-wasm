from pathlib import Path
import sys
from unittest.mock import patch
import copy
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent / 'release'))
from release import ReleaseError


class CoreRef(unittest.TestCase):
    def select(self, dependency):
        from core_ref import pinned_ref
        return pinned_ref('[dependencies]\nminigraf = ' + dependency + '\n')

    def test_registry_pins_select_their_tag(self):
        for dependency in ['"=2.0.12"', '"2.0.12"', '{ version = "=2.0.12", features = ["browser"] }']:
            with self.subTest(dependency=dependency):
                self.assertEqual(self.select(dependency), 'v2.0.12')
        self.assertEqual(self.select('"=3.0.0-alpha"'), 'v3.0.0-alpha')

    def test_git_pin_selects_exact_revision(self):
        self.assertEqual(self.select('{ git = "https://github.com/project-minigraf/minigraf", rev = "0123456789abcdef0123456789abcdef01234567", features = ["browser"] }'),
                         '0123456789abcdef0123456789abcdef01234567')

    def test_moving_or_ambiguous_sources_fail(self):
        for dependency in ['"*"', '"^2.0.12"', '">=2.0.12"',
                           '{ git = "url", branch = "main" }',
                           '{ git = "https://example.com/other", rev = "0123456789abcdef0123456789abcdef01234567" }',
                           '{ version = "2.0.12", rev = "0123456789abcdef0123456789abcdef01234567" }',
                           '{ git = "url", rev = "main" }',
                           '{ git = "url", rev = "abc123" }',
                           '{ path = "../core", version = "2.0.12" }',
                           '{ version = "2.0.12", registry = "other" }',
                           '{ git = "url", rev = "0123456789abcdef0123456789abcdef01234567", branch = "main" }']:
            with self.subTest(dependency=dependency), self.assertRaises(ReleaseError):
                self.select(dependency)


    def test_selection_resolves_registry_tag_and_rejects_non_commit(self):
        import core_ref
        sha = 'a' * 40
        for objects in [
            [{'object': {'type': 'commit', 'sha': sha}}],
            [{'object': {'type': 'tag', 'sha': 'b' * 40}}, {'object': {'type': 'commit', 'sha': sha}}],
        ]:
            with self.subTest(objects=objects), patch('storage.api', side_effect=objects):
                self.assertEqual(core_ref.core_sha('v2.0.12'), sha)
        for obj in [{'type': 'tree', 'sha': sha}, {'type': 'commit', 'sha': 'main'}]:
            with self.subTest(obj=obj), patch('storage.api', return_value={'object': obj}):
                with self.assertRaises(ReleaseError):
                    core_ref.core_sha('v2.0.12')
        with patch('storage.api', side_effect=ReleaseError('missing v2.0.12')):
            with self.assertRaisesRegex(ReleaseError, 'v2.0.12'):
                core_ref.core_sha('v2.0.12')
        with patch('storage.api', side_effect=AssertionError('Git pins need no tag lookup')):
            self.assertEqual(core_ref.core_sha(sha), sha)

    def test_requested_core_cannot_override_the_source_pin(self):
        import core_ref
        manifest = '[dependencies]\nminigraf = "=2.0.12"\n'
        sha = 'a' * 40
        with patch('storage.api', return_value={'object': {'type': 'commit', 'sha': sha}}):
            for requested in ['', 'v2.0.12', sha]:
                self.assertEqual(core_ref.select(manifest, requested), sha)
            for requested in ['main', 'v3', 'v2.0.13', 'b' * 40]:
                with self.subTest(requested=requested), self.assertRaisesRegex(ReleaseError, requested):
                    core_ref.select(manifest, requested)

    def test_wasi_graph_matches_checked_out_pin(self):
        import core_ref
        manifest = '[dependencies]\nminigraf = "=2.0.12"\n'
        sha = 'a' * 40
        graph = {'packages': [{'id': 'core', 'name': 'minigraf', 'version': '2.0.12',
                               'source': None, 'features': {'default': []}}],
                 'resolve': {'root': 'core', 'nodes': [{'id': 'core', 'features': ['default']}]}}
        self.assertEqual(core_ref.check_core(manifest, sha, sha, graph),
                         {'sha': sha, 'version': '2.0.12', 'features': ['default'], 'target': 'wasm32-wasip1'})
        for field, value in [('version', '3.0.0'), ('name', 'other'), ('source', 'registry+wrong')]:
            bad = copy.deepcopy(graph)
            bad['packages'][0][field] = value
            with self.subTest(field=field), self.assertRaises(ReleaseError):
                core_ref.check_core(manifest, sha, sha, bad)
        bad = copy.deepcopy(graph)
        bad['resolve']['nodes'][0]['features'] = ['default', 'browser']
        with self.assertRaises(ReleaseError):
            core_ref.check_core(manifest, sha, sha, bad)
        with self.assertRaisesRegex(ReleaseError, 'SHA'):
            core_ref.check_core(manifest, 'b' * 40, sha, graph)
        for invalid in ['', None, 'main', 'abc123']:
            with self.subTest(sha=invalid), self.assertRaisesRegex(ReleaseError, 'SHA'):
                core_ref.check_core(manifest, invalid, invalid, graph)
        git = '[dependencies]\nminigraf = {git = "https://github.com/project-minigraf/minigraf", rev = "' + sha + '"}\n'
        graph['packages'][0]['version'] = '2.0.5'
        self.assertEqual(core_ref.check_core(git, sha, sha, graph)['version'], '2.0.5')


if __name__ == '__main__':
    unittest.main()
