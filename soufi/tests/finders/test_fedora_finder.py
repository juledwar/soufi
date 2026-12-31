import io
from types import SimpleNamespace
from unittest import mock

import zstandard

from soufi import finder
from soufi.finders import yum
from soufi.testing import base


class TestFedoraFinder(base.TestCase):
    def make_finder(self, version='1-2.fc42', **kwargs):
        return finder.factory(
            'fedora',
            'tool-libs',
            version,
            finder.SourceType.os,
            cache_backend='dogpile.cache.memory',
            **kwargs,
        )

    def test_release_and_update_layouts(self):
        fedora = self.make_finder()
        self.patch(fedora, 'test_url').return_value = True
        baseurl = 'https://dl.fedoraproject.org/pub/fedora/linux'
        self.assertEqual(
            [
                f'{baseurl}/releases/42/Everything/x86_64/os/',
                f'{baseurl}/updates/42/Everything/x86_64/',
            ],
            list(fedora.generate_binary_repos()),
        )
        self.assertEqual(
            [
                f'{baseurl}/releases/42/Everything/source/tree/',
                f'{baseurl}/updates/42/Everything/source/tree/',
            ],
            list(fedora.generate_source_repos()),
        )

    def test_custom_mirror_and_repo_subset(self):
        fedora = self.make_finder(
            '1-2', repos=['updates'], repodirs=['https://mirror.test/']
        )
        self.patch(
            fedora, 'get_url'
        ).return_value.text = (
            '<a href="9/">9</a><a href="42/">42</a><a href="../">up</a>'
        )
        self.patch(fedora, 'test_url').side_effect = [True, False]
        self.assertEqual(
            ['https://mirror.test/updates/42/Everything/source/tree/'],
            list(fedora.generate_source_repos()),
        )

    def test_find_with_explicit_repos(self):
        binary = 'https://mirror.test/binary/'
        source = 'https://mirror.test/source/'
        fedora = self.make_finder(binary_repos=[binary], source_repos=[source])
        pkg = SimpleNamespace(
            evr='0:1-2.fc42',
            vr='1-2.fc42',
            sourcerpm='tool-1-2.fc42.src.rpm',
            location='Packages/t/tool-1-2.fc42.src.rpm',
        )
        self.patch(finder, 'do_task').side_effect = [
            (binary, {'tool-libs': [pkg]}),
            (source, {'tool': [pkg]}),
        ]
        head = self.patch(fedora, 'test_url')
        head.return_value = True
        self.assertEqual([source + pkg.location], fedora.find().urls)
        head.assert_called_with(source + pkg.location)

    def setup_zstd_metadata(self):
        index = b"""<repomd xmlns="http://linux.duke.edu/metadata/repo">
          <data type="primary"><location href="repodata/primary.xml.zst"/>
          </data></repomd>"""
        primary = b"""<metadata xmlns="http://linux.duke.edu/metadata/common">
          <package type="rpm"><name>tool</name>
          <version epoch="0" ver="1" rel="2.fc42"/>
          <location href="Packages/t/tool-1-2.fc42.src.rpm"/>
          </package></metadata>"""
        get = self.patch(yum.requests, 'get')
        responses = [mock.MagicMock(), mock.MagicMock()]
        compressed = zstandard.ZstdCompressor().compress(primary)
        for response, data in zip(responses, [index, compressed]):
            response.__enter__.return_value.raw = io.BytesIO(data)
        get.side_effect = responses

    def test_zstd_metadata(self):
        self.setup_zstd_metadata()
        packages = yum.load_repomd('https://mirror.test/source/')
        self.assertEqual('1-2.fc42', packages['tool'][0].vr)

    @mock.patch.dict('sys.modules', {'zstandard': None})
    def test_zstd_dependency_hint(self):
        self.setup_zstd_metadata()
        with self.assertRaisesRegex(ImportError, r'soufi\[fedora\]'):
            yum.load_repomd('https://mirror.test/source/')
