# Copyright (c) 2021-2023 Cisco Systems, Inc. and its affiliates
# All rights reserved.

from unittest import mock

import requests
import testtools

from soufi import exceptions
from soufi.finder import SourceType
from soufi.finders import java
from soufi.testing import base


class TestJavaFinder(base.TestCase):
    def make_finder(self, name=None, version=None):
        if name is None:
            name = self.factory.make_string('name')
        if version is None:
            version = self.factory.make_string('version')
        return java.JavaFinder(name, version, SourceType.java)

    def test_get_source_url(self):
        finder = self.make_finder()
        group = 'org.example'
        url = self.factory.make_url()
        source_data = dict(
            response=dict(
                docs=[dict(g=group, a=finder.name, v=finder.version)]
            )
        )
        source_response = mock.Mock()
        source_response.json.return_value = source_data
        get = self.patch(finder, 'get_url')
        get.return_value = source_response
        head = self.patch(finder, 'test_url')
        head.return_value = mock.Mock(url=url)
        found_url = finder.get_source_url()
        self.assertEqual(found_url, url)
        expected = dict(
            q=(
                f'a:{java._solr_literal(finder.name)} AND '
                f'v:{java._solr_literal(finder.version)} AND l:sources'
            ),
            rows=100,
            core='gav',
            wt='json',
        )
        get.assert_called_once_with(
            java.MAVEN_CENTRAL_SEARCH_URL, params=expected
        )
        head.assert_called_once_with(
            f'https://repo.maven.apache.org/maven2/org/example/{finder.name}/'
            f'{finder.version}/{finder.name}-{finder.version}-sources.jar'
        )

    def test_get_source_info_raises_when_get_response_fails(self):
        self.patch_get_with_response(requests.codes.bad)
        finder = self.make_finder()
        with testtools.ExpectedException(exceptions.SourceNotFound):
            finder.get_source_url()

    def test_get_source_info_raises_when_search_times_out(self):
        finder = self.make_finder()
        self.patch(
            finder, 'get_url'
        ).side_effect = requests.exceptions.ReadTimeout
        with testtools.ExpectedException(exceptions.SourceNotFound):
            finder.get_source_url()

    def test_unscoped_lookup_retries_with_legacy_maven_search(self):
        finder = self.make_finder(name='jsr305', version='3.0.2')
        response = mock.Mock()
        response.json.return_value = {
            'response': {
                'docs': [
                    dict(g='com.google.code.findbugs', a='jsr305', v='3.0.2')
                ]
            }
        }
        get_url = self.patch(finder, 'get_url')
        get_url.side_effect = [requests.exceptions.ReadTimeout(), response]
        archive = (
            'https://repo.maven.apache.org/maven2/com/google/code/findbugs/'
            'jsr305/3.0.2/jsr305-3.0.2-sources.jar'
        )
        test_url = self.patch(finder, 'test_url')
        test_url.return_value = mock.Mock(url=archive)

        source = finder.find()

        self.assertEqual([archive], source.urls)
        self.assertEqual('maven-sources-jar', source.discovery_path)
        params = dict(
            q='a:"jsr305" AND v:"3.0.2" AND l:sources',
            rows=100,
            core='gav',
            wt='json',
        )
        self.assertEqual(
            [
                mock.call(java.MAVEN_CENTRAL_SEARCH_URL, params=params),
                mock.call(java.MAVEN_SEARCH_URL, params=params),
            ],
            get_url.call_args_list,
        )
        test_url.assert_called_once_with(archive)

    def test_falls_back_to_github_tag_from_exact_artifact_pom(self):
        finder = self.make_finder(name='example-library', version='2.4.1')
        response = mock.Mock()
        response.json.return_value = {'response': {'docs': []}}
        artifact_response = mock.Mock()
        artifact_response.json.return_value = {
            'response': {
                'docs': [
                    {'g': 'org.example', 'a': finder.name, 'v': finder.version}
                ]
            }
        }
        get_url = self.patch(finder, 'get_url')
        get_url.side_effect = [
            response,
            artifact_response,
            mock.Mock(
                content=b'<project><scm><connection>'
                b'scm:git:https://github.com/example/library.git'
                b'</connection><tag>v2.4.1</tag></scm></project>'
            ),
        ]
        found = mock.Mock(
            url=(
                'https://codeload.github.com/example/library/'
                'tar.gz/refs/tags/v2.4.1'
            )
        )
        test_url = self.patch(finder, 'test_url')
        test_url.side_effect = [False, False, found]

        source_url = finder.get_source_url()

        self.assertEqual(found.url, source_url)
        self.assertEqual('maven-pom-github-tag-archive', finder.discovery_path)
        self.assertEqual(
            [
                mock.call(
                    java.MAVEN_CENTRAL_SEARCH_URL,
                    params=dict(
                        q='a:"example-library" AND v:"2.4.1" AND l:sources',
                        rows=100,
                        core='gav',
                        wt='json',
                    ),
                ),
                mock.call(
                    java.MAVEN_CENTRAL_SEARCH_URL,
                    params=dict(
                        q='a:"example-library" AND v:"2.4.1"',
                        rows=100,
                        core='gav',
                        wt='json',
                    ),
                ),
                mock.call(
                    'https://repo.maven.apache.org/maven2/org/example/'
                    'example-library/2.4.1/example-library-2.4.1.pom'
                ),
            ],
            get_url.call_args_list,
        )
        self.assertEqual(
            [
                mock.call(
                    'https://repo.maven.apache.org/maven2/org/example/'
                    'example-library/2.4.1/example-library-2.4.1-sources.jar'
                ),
                mock.call(
                    'https://codeload.github.com/example/library/tar.gz/'
                    'refs/tags/v2.4.1'
                ),
                mock.call(
                    'https://codeload.github.com/example/library/tar.gz/'
                    'refs/tags/2.4.1'
                ),
            ],
            test_url.call_args_list,
        )

    def test_rejects_mismatched_maven_search_result(self):
        finder = self.make_finder(name='wanted', version='1.0')
        response = mock.Mock()
        response.json.return_value = {
            'response': {
                'docs': [{'g': 'org.example', 'a': 'other', 'v': '1.0'}]
            }
        }
        artifact_response = mock.Mock()
        artifact_response.json.return_value = {'response': {'docs': []}}
        self.patch(finder, 'get_url').side_effect = [
            response,
            artifact_response,
        ]
        test_url = self.patch(finder, 'test_url')

        self.assertRaises(exceptions.SourceNotFound, finder.get_source_url)
        test_url.assert_not_called()

    def test_github_repository_requires_github_host_and_repository_path(self):
        self.assertIsNone(
            java._github_repository('https://example.com/owner/repo')
        )
        self.assertIsNone(java._github_repository('https://github.com/owner'))
        self.assertIsNone(
            java._github_repository('https://github.com/owner/.git')
        )

    def test_github_repository_strips_git_suffix_after_trailing_slashes(self):
        self.assertEqual(
            'owner/repo',
            java._github_repository('https://github.com/owner/repo.git/'),
        )
        self.assertEqual(
            'owner/repo',
            java._github_repository('git@github.com:owner/repo.git/'),
        )

    def test_github_repository_ignores_multi_module_path_suffix(self):
        self.assertEqual(
            'netty/netty',
            java._github_repository(
                'scm:git:git://github.com/netty/netty.git/netty-all'
            ),
        )

    def test_malformed_scm_uses_project_homepage(self):
        finder = self.make_finder(name='child', version='2.0')
        self.patch(finder, 'get_url').return_value = mock.Mock(
            content=(
                b'<project><scm><connection>'
                b'scm:git:https://[github.com/example/broken'
                b'</connection></scm>'
                b'<url>https://github.com/example/project</url></project>'
            )
        )
        test_url = self.patch(finder, 'test_url')
        archive_url = (
            'https://codeload.github.com/example/project/tar.gz/refs/tags/v2.0'
        )
        test_url.return_value = mock.Mock(url=archive_url)

        self.assertEqual(archive_url, finder._source_from_pom('org.example'))
        test_url.assert_called_once_with(archive_url)

    def test_unparseable_github_scm_still_inherits_parent_scm(self):
        finder = self.make_finder(name='child', version='2.0')
        child = mock.Mock(
            content=(
                b'<project><scm><connection>'
                b'scm:git:https://github.com/'
                b'</connection></scm><parent><groupId>org.example</groupId>'
                b'<artifactId>parent</artifactId><version>1.0</version>'
                b'</parent></project>'
            )
        )
        parent = mock.Mock(
            content=(
                b'<project><scm><connection>'
                b'scm:git:git://github.com/example/parent.git'
                b'</connection></scm></project>'
            )
        )
        self.patch(finder, 'get_url').side_effect = [child, parent]
        archive = mock.Mock(url='https://example.com/source.tar.gz')
        test_url = self.patch(finder, 'test_url')
        test_url.side_effect = [False, archive]

        self.assertEqual(
            archive.url, finder._source_from_pom('org.example.child')
        )
        self.assertEqual(
            [
                mock.call(
                    'https://codeload.github.com/example/parent/'
                    'tar.gz/refs/tags/v2.0'
                ),
                mock.call(
                    'https://codeload.github.com/example/parent/'
                    'tar.gz/refs/tags/2.0'
                ),
            ],
            test_url.call_args_list,
        )

    def test_solr_literal_keeps_punctuation_inside_quotes(self):
        self.assertEqual(
            '"1.0.0+build:metadata"',
            java._solr_literal('1.0.0+build:metadata'),
        )
        self.assertEqual(
            r'"example\\repo\"tag"', java._solr_literal(r'example\repo"tag')
        )

    def test_pom_uses_child_tag_with_inherited_scm(self):
        finder = self.make_finder(name='child', version='2.0')
        child = mock.Mock(
            content=(
                b'<project><parent><groupId>org.example</groupId>'
                b'<artifactId>parent</artifactId><version>1.0</version>'
                b'</parent><scm><tag>release-2.0</tag></scm></project>'
            )
        )
        parent = mock.Mock(
            content=(
                b'<project><scm><connection>'
                b'scm:git:https://github.com/example/parent.git'
                b'</connection><tag>v1.0</tag></scm></project>'
            )
        )
        get_url = self.patch(finder, 'get_url')
        get_url.side_effect = [child, parent]
        archive = mock.Mock(url='https://example.com/source.tar.gz')
        test_url = self.patch(finder, 'test_url')
        test_url.return_value = archive

        self.assertEqual(
            archive.url, finder._source_from_pom('org.example.child')
        )
        self.assertEqual(
            'https://repo.maven.apache.org/maven2/org/example/child/child/'
            '2.0/child-2.0.pom',
            get_url.call_args_list[0].args[0],
        )
        self.assertEqual(
            'https://repo.maven.apache.org/maven2/org/example/parent/1.0/'
            'parent-1.0.pom',
            get_url.call_args_list[1].args[0],
        )
        self.assertEqual(
            [
                mock.call(
                    'https://codeload.github.com/example/parent/tar.gz/'
                    'refs/tags/release-2.0'
                ),
            ],
            test_url.call_args_list,
        )

    def test_pom_does_not_inherit_scm_from_unrelated_parent(self):
        finder = self.make_finder(name='child', version='2.0')
        response = mock.Mock(
            content=(
                b'<project><parent><groupId>org.framework</groupId>'
                b'<artifactId>framework-parent</artifactId>'
                b'<version>1.0</version></parent></project>'
            )
        )
        get_url = self.patch(finder, 'get_url')
        get_url.return_value = response
        test_url = self.patch(finder, 'test_url')

        self.assertIsNone(finder._source_from_pom('org.example.application'))
        get_url.assert_called_once_with(
            'https://repo.maven.apache.org/maven2/org/example/'
            'application/child/2.0/child-2.0.pom'
        )
        test_url.assert_not_called()

    def test_pom_skips_parent_with_invalid_coordinates(self):
        finder = self.make_finder(name='child', version='2.0')
        get_url = self.patch(finder, 'get_url')
        get_url.return_value = mock.Mock(
            content=(
                b'<project><parent><groupId>org.example</groupId>'
                b'<artifactId>parent</artifactId><version>..</version>'
                b'</parent></project>'
            )
        )
        test_url = self.patch(finder, 'test_url')

        self.assertIsNone(finder._source_from_pom('org.example'))
        get_url.assert_called_once_with(
            'https://repo.maven.apache.org/maven2/org/example/'
            'child/2.0/child-2.0.pom'
        )
        test_url.assert_not_called()

    def test_pom_does_not_inherit_parent_scm_over_explicit_unsupported_scm(
        self,
    ):
        finder = self.make_finder(name='child', version='2.0')
        response = mock.Mock(
            content=(
                b'<project><parent><groupId>org.example</groupId>'
                b'<artifactId>parent</artifactId><version>1.0</version>'
                b'</parent><scm><connection>'
                b'scm:git:https://gitlab.com/example/child.git'
                b'</connection></scm></project>'
            )
        )
        get_url = self.patch(finder, 'get_url')
        get_url.return_value = response
        test_url = self.patch(finder, 'test_url')

        self.assertIsNone(finder._source_from_pom('org.example.child'))
        get_url.assert_called_once_with(
            'https://repo.maven.apache.org/maven2/org/example/child/'
            'child/2.0/child-2.0.pom'
        )
        test_url.assert_not_called()

    def test_pom_inherits_parent_when_child_scm_is_unresolved(self):
        finder = self.make_finder(name='child', version='2.0')
        child = mock.Mock(
            content=(
                b'<project><parent><groupId>org.example</groupId>'
                b'<artifactId>parent</artifactId><version>1.0</version>'
                b'</parent><scm><connection>'
                b'scm:git:https://github.com/example/${project.artifactId}.git'
                b'</connection></scm></project>'
            )
        )
        parent = mock.Mock(
            content=(
                b'<project><scm><connection>'
                b'https://github.com/example/parent.git'
                b'</connection></scm></project>'
            )
        )
        get_url = self.patch(finder, 'get_url')
        get_url.side_effect = [child, parent]
        archive = mock.Mock(url='https://example.com/source.tar.gz')
        test_url = self.patch(finder, 'test_url')
        test_url.return_value = archive

        self.assertEqual(
            archive.url, finder._source_from_pom('org.example.child')
        )
        self.assertEqual(
            [
                mock.call(
                    'https://repo.maven.apache.org/maven2/org/example/child/'
                    'child/2.0/child-2.0.pom'
                ),
                mock.call(
                    'https://repo.maven.apache.org/maven2/org/example/parent/'
                    '1.0/parent-1.0.pom'
                ),
            ],
            get_url.call_args_list,
        )
        self.assertEqual(
            [
                mock.call(
                    'https://codeload.github.com/example/parent/tar.gz/'
                    'refs/tags/v2.0'
                ),
            ],
            test_url.call_args_list,
        )

    def test_pom_ignores_nested_scm_and_uses_project_scm(self):
        finder = self.make_finder(name='child', version='2.0')
        response = mock.Mock(
            content=(
                b'<project><build><plugins><plugin><configuration>'
                b'<scm><connection>https://github.com/wrong/repo.git'
                b'</connection></scm></configuration></plugin></plugins>'
                b'</build><scm><connection>'
                b'https://github.com/right/repo.git'
                b'</connection></scm></project>'
            )
        )
        self.patch(finder, 'get_url').return_value = response
        archive = mock.Mock(url='https://example.com/source.tar.gz')
        test_url = self.patch(finder, 'test_url')
        test_url.return_value = archive

        self.assertEqual(archive.url, finder._source_from_pom('org.example'))
        self.assertEqual(
            [
                mock.call(
                    'https://codeload.github.com/right/repo/tar.gz/'
                    'refs/tags/v2.0'
                ),
            ],
            test_url.call_args_list,
        )

    def test_pom_ignores_nested_parent_element(self):
        finder = self.make_finder(name='child', version='2.0')
        response = mock.Mock(
            content=(
                b'<project><build><plugins><plugin><configuration>'
                b'<parent><groupId>org.example</groupId>'
                b'<artifactId>wrong-parent</artifactId><version>1.0</version>'
                b'</parent></configuration></plugin></plugins></build>'
                b'</project>'
            )
        )
        get_url = self.patch(finder, 'get_url')
        get_url.return_value = response
        test_url = self.patch(finder, 'test_url')

        self.assertIsNone(finder._source_from_pom('org.example.child'))
        get_url.assert_called_once_with(
            'https://repo.maven.apache.org/maven2/org/example/child/'
            'child/2.0/child-2.0.pom'
        )
        test_url.assert_not_called()

    def test_pom_does_not_probe_unresolved_or_floating_tags(self):
        finder = self.make_finder(name='child', version='2.0')
        response = mock.Mock(
            content=(
                b'<project><scm><connection>'
                b'https://github.com/example/project.git'
                b'</connection><tag>${project.version}</tag></scm></project>'
            )
        )
        self.patch(finder, 'get_url').return_value = response
        archive = mock.Mock(url='https://example.com/source.tar.gz')
        test_url = self.patch(finder, 'test_url')
        test_url.side_effect = [False, archive]

        self.assertEqual(archive.url, finder._source_from_pom('org.example'))
        self.assertEqual(
            [
                mock.call(
                    'https://codeload.github.com/example/project/tar.gz/'
                    'refs/tags/v2.0'
                ),
                mock.call(
                    'https://codeload.github.com/example/project/tar.gz/'
                    'refs/tags/2.0'
                ),
            ],
            test_url.call_args_list,
        )

    def test_pom_does_not_probe_main_as_a_tag(self):
        finder = self.make_finder(name='child', version='2.0')
        response = mock.Mock(
            content=(
                b'<project><scm><connection>'
                b'https://github.com/example/project.git'
                b'</connection><tag>main</tag></scm></project>'
            )
        )
        self.patch(finder, 'get_url').return_value = response
        test_url = self.patch(finder, 'test_url')
        test_url.return_value = False

        self.assertIsNone(finder._source_from_pom('org.example'))
        self.assertEqual(
            [
                mock.call(
                    'https://codeload.github.com/example/project/tar.gz/'
                    'refs/tags/v2.0'
                ),
                mock.call(
                    'https://codeload.github.com/example/project/tar.gz/'
                    'refs/tags/2.0'
                ),
            ],
            test_url.call_args_list,
        )

    def test_parent_pom_timeout_uses_project_homepage(self):
        finder = self.make_finder(name='child', version='2.0')
        child = mock.Mock(
            content=(
                b'<project><parent><groupId>org.example</groupId>'
                b'<artifactId>parent</artifactId><version>1.0</version>'
                b'</parent><url>https://github.com/example/project</url></project>'
            )
        )
        get_url = self.patch(finder, 'get_url')
        get_url.side_effect = [child, requests.exceptions.ReadTimeout()]
        test_url = self.patch(finder, 'test_url')
        archive_url = (
            'https://codeload.github.com/example/project/tar.gz/refs/tags/2.0'
        )
        test_url.side_effect = [False, mock.Mock(url=archive_url)]

        self.assertEqual(
            archive_url, finder._source_from_pom('org.example.child')
        )
        self.assertEqual(
            [
                mock.call(
                    'https://codeload.github.com/example/project/tar.gz/'
                    'refs/tags/v2.0'
                ),
                mock.call(
                    'https://codeload.github.com/example/project/tar.gz/'
                    'refs/tags/2.0'
                ),
            ],
            test_url.call_args_list,
        )

    def test_pom_without_scm_or_homepage_returns_none(self):
        finder = self.make_finder(name='child', version='2.0')
        response = mock.Mock(content=b'<project></project>')
        self.patch(finder, 'get_url').return_value = response

        self.assertIsNone(finder._source_from_pom('org.example'))

    def test_ambiguous_artifact_groups_reject_pom_fallback(self):
        finder = self.make_finder(name='client', version='1.0')
        source_response = mock.Mock()
        source_response.json.return_value = {'response': {'docs': []}}
        artifact_response = mock.Mock()
        artifact_response.json.return_value = {
            'response': {
                'docs': [
                    {'g': 'org.first', 'a': 'client', 'v': '1.0'},
                    {'g': 'org.second', 'a': 'client', 'v': '1.0'},
                ]
            }
        }
        self.patch(finder, 'get_url').side_effect = [
            source_response,
            artifact_response,
        ]
        test_jar = self.patch(finder, '_test_sources_jar')
        test_jar.return_value = None
        from_pom = self.patch(finder, '_source_from_pom')

        self.assertRaises(exceptions.SourceNotFound, finder.get_source_url)
        self.assertEqual(
            [mock.call('org.first'), mock.call('org.second')],
            test_jar.call_args_list,
        )
        from_pom.assert_not_called()

    def test_ambiguous_sources_groups_can_return_published_jar(self):
        finder = self.make_finder(name='client', version='1.0')
        source_response = mock.Mock()
        source_response.json.return_value = {
            'response': {
                'docs': [
                    {'g': 'org.first', 'a': 'client', 'v': '1.0'},
                    {'g': 'org.second', 'a': 'client', 'v': '1.0'},
                ]
            }
        }
        get_url = self.patch(finder, 'get_url')
        get_url.return_value = source_response
        test_jar = self.patch(finder, '_test_sources_jar')
        test_jar.side_effect = [None, 'https://example.com/sources.jar']
        from_pom = self.patch(finder, '_source_from_pom')

        self.assertEqual(
            'https://example.com/sources.jar', finder.get_source_url()
        )
        self.assertEqual('maven-sources-jar', finder.discovery_path)
        get_url.assert_called_once_with(
            java.MAVEN_CENTRAL_SEARCH_URL,
            params=dict(
                q='a:"client" AND v:"1.0" AND l:sources',
                rows=100,
                core='gav',
                wt='json',
            ),
        )
        self.assertEqual(
            [mock.call('org.first'), mock.call('org.second')],
            test_jar.call_args_list,
        )
        from_pom.assert_not_called()

    def test_source_jar_group_probes_are_bounded(self):
        finder = self.make_finder(name='client', version='1.0')
        groups = [f'org.group{index}' for index in range(8)]
        response = mock.Mock()
        response.json.return_value = {
            'response': {
                'docs': [
                    {'g': group, 'a': 'client', 'v': '1.0'} for group in groups
                ]
            }
        }
        self.patch(finder, 'get_url').return_value = response
        test_jar = self.patch(finder, '_test_sources_jar')
        test_jar.return_value = None
        from_pom = self.patch(finder, '_source_from_pom')

        self.assertRaises(exceptions.SourceNotFound, finder.get_source_url)
        self.assertEqual(
            [
                mock.call(group)
                for group in groups[: java.MAX_SOURCE_GROUPS_TO_PROBE]
            ],
            test_jar.call_args_list,
        )
        from_pom.assert_not_called()

    def test_unique_sources_group_uses_its_pom_before_other_groups(self):
        finder = self.make_finder(name='client', version='1.0')
        source_response = mock.Mock()
        source_response.json.return_value = {
            'response': {
                'docs': [
                    {'g': 'org.example', 'a': 'client', 'v': '1.0'},
                ]
            }
        }
        get_url = self.patch(finder, 'get_url')
        get_url.return_value = source_response
        test_jar = self.patch(finder, '_test_sources_jar')
        test_jar.return_value = None
        from_pom = self.patch(finder, '_source_from_pom')
        from_pom.return_value = 'https://example.com/source.tar.gz'

        self.assertEqual(
            'https://example.com/source.tar.gz', finder.get_source_url()
        )
        get_url.assert_called_once_with(
            java.MAVEN_CENTRAL_SEARCH_URL,
            params=dict(
                q='a:"client" AND v:"1.0" AND l:sources',
                rows=100,
                core='gav',
                wt='json',
            ),
        )
        test_jar.assert_called_once_with('org.example')
        from_pom.assert_called_once_with('org.example')

    def test_group_id_finds_sources_even_when_search_is_unavailable(self):
        finder = java.JavaFinder(
            'jsr305',
            '3.0.2',
            SourceType.java,
            group_id='com.google.code.findbugs',
        )
        get_url = self.patch(finder, 'get_url')
        get_url.side_effect = requests.exceptions.ReadTimeout()
        url = (
            'https://repo.maven.apache.org/maven2/com/google/code/findbugs/'
            'jsr305/3.0.2/jsr305-3.0.2-sources.jar'
        )
        test_url = self.patch(finder, 'test_url')
        test_url.return_value = mock.Mock(url=url)

        source = finder.find()

        self.assertEqual([url], source.urls)
        self.assertEqual('maven-sources-jar', source.discovery_path)
        test_url.assert_called_once_with(url)
        get_url.assert_not_called()

    def test_group_id_falls_back_to_pom_for_same_publisher(self):
        finder = java.JavaFinder(
            'client', '1.0', SourceType.java, group_id='org.example'
        )
        get_url = self.patch(finder, 'get_url')
        get_url.return_value = mock.Mock(
            content=(
                b'<project><scm><connection>'
                b'https://github.com/example/client.git'
                b'</connection></scm></project>'
            )
        )
        archive = (
            'https://codeload.github.com/example/client/tar.gz/refs/tags/v1.0'
        )
        test_url = self.patch(finder, 'test_url')
        test_url.side_effect = [False, mock.Mock(url=archive)]

        self.assertEqual(archive, finder.get_source_url())
        self.assertEqual('maven-pom-github-tag-archive', finder.discovery_path)
        self.assertEqual(
            [
                mock.call(
                    'https://repo.maven.apache.org/maven2/org/example/'
                    'client/1.0/client-1.0-sources.jar'
                ),
                mock.call(archive),
            ],
            test_url.call_args_list,
        )
        get_url.assert_called_once_with(
            'https://repo.maven.apache.org/maven2/org/example/'
            'client/1.0/client-1.0.pom'
        )

    def test_invalid_exact_coordinates_skip_repository_requests(self):
        finder = java.JavaFinder(
            'client', '..', SourceType.java, group_id='org.example'
        )
        get_url = self.patch(finder, 'get_url')
        test_url = self.patch(finder, 'test_url')

        self.assertRaises(exceptions.SourceNotFound, finder.get_source_url)
        get_url.assert_not_called()
        test_url.assert_not_called()

    def test_returns_sources_jar_from_unique_artifact_candidate(self):
        finder = self.make_finder(name='client', version='1.0')
        source_response = mock.Mock()
        source_response.json.return_value = {'response': {'docs': []}}
        artifact_response = mock.Mock()
        artifact_response.json.return_value = {
            'response': {
                'docs': [
                    {'g': 'org.first', 'a': 'client', 'v': '1.0'},
                ]
            }
        }
        self.patch(finder, 'get_url').side_effect = [
            source_response,
            artifact_response,
        ]
        source_url = 'https://example.com/client-sources.jar'
        test_jar = self.patch(finder, '_test_sources_jar')
        test_jar.return_value = source_url
        from_pom = self.patch(finder, '_source_from_pom')

        self.assertEqual(source_url, finder.get_source_url())
        test_jar.assert_called_once_with('org.first')
        from_pom.assert_not_called()

    def test_artifact_search_failure_raises_source_not_found(self):
        finder = self.make_finder()
        source_response = mock.Mock()
        source_response.json.return_value = {'response': {'docs': []}}
        self.patch(finder, 'get_url').side_effect = [
            source_response,
            exceptions.DownloadError('unavailable'),
            exceptions.DownloadError('unavailable'),
        ]

        self.assertRaises(exceptions.SourceNotFound, finder.get_source_url)

    def test_artifact_pom_timeout_raises_source_not_found(self):
        finder = self.make_finder(name='module', version='2.0')
        source_response = mock.Mock()
        source_response.json.return_value = {'response': {'docs': []}}
        artifact_response = mock.Mock()
        artifact_response.json.return_value = {
            'response': {
                'docs': [{'g': 'org.example', 'a': 'module', 'v': '2.0'}]
            }
        }
        self.patch(finder, 'get_url').side_effect = [
            source_response,
            artifact_response,
            requests.exceptions.ReadTimeout(),
        ]
        self.patch(finder, 'test_url').return_value = False

        self.assertRaises(exceptions.SourceNotFound, finder.find)

    def test_artifact_search_rejects_mismatched_coordinates(self):
        finder = self.make_finder(name='wanted', version='1.0')
        source_response = mock.Mock()
        source_response.json.return_value = {'response': {'docs': []}}
        artifact_response = mock.Mock()
        artifact_response.json.return_value = {
            'response': {
                'docs': [
                    {'g': 'org.example', 'a': 'other', 'v': '1.0'},
                ]
            }
        }
        self.patch(finder, 'get_url').side_effect = [
            source_response,
            artifact_response,
        ]
        test_jar = self.patch(finder, '_test_sources_jar')
        from_pom = self.patch(finder, '_source_from_pom')

        self.assertRaises(exceptions.SourceNotFound, finder.get_source_url)
        test_jar.assert_not_called()
        from_pom.assert_not_called()

    def test_get_source_info_raises_when_head_response_fails(self):
        group = self.factory.make_string()
        finder = self.make_finder()
        data = dict(
            response=dict(
                docs=[dict(g=group, a=finder.name, v=finder.version)]
            )
        )
        self.patch_get_with_response(requests.codes.ok, json=data)
        self.patch_head_with_response(requests.codes.not_found)
        with testtools.ExpectedException(exceptions.SourceNotFound):
            finder.get_source_url()

    def test_get_source_info_raises_when_head_response_times_out(self):
        group = self.factory.make_string()
        finder = self.make_finder()
        data = dict(
            response=dict(
                docs=[dict(g=group, a=finder.name, v=finder.version)]
            )
        )
        self.patch_get_with_response(requests.codes.ok, json=data)
        head = self.patch(requests, 'head')
        head.side_effect = requests.exceptions.Timeout
        with testtools.ExpectedException(exceptions.SourceNotFound):
            finder.get_source_url()

    def test_find(self):
        url = self.factory.make_url()
        finder = self.make_finder()
        self.patch(finder, 'get_source_url').return_value = url

        disc_source = finder.find()
        self.assertIsInstance(disc_source, java.JavaDiscoveredSource)
        self.assertEqual([url], disc_source.urls)

    def test_get_release_history(self):
        finder = self.make_finder(name=self.factory.make_string())
        data = {
            'response': {
                'docs': [
                    {'v': '2.0.0', 'timestamp': 2000},
                    {'v': '1.0.0', 'timestamp': 1000},
                ]
            }
        }
        self.patch_get_with_response(requests.codes.ok, json=data)

        history = finder.get_release_history()
        self.assertEqual(
            ['1.0.0', '2.0.0'], [item['version'] for item in history]
        )

    def test_get_release_history_sorts_none_timestamp_as_oldest(self):
        finder = self.make_finder(name=self.factory.make_string())
        data = {
            'response': {
                'docs': [
                    {'v': '4.0.2'},
                    {'v': '5.1.0.RELEASE', 'timestamp': 1514764800000},
                ]
            }
        }
        self.patch_get_with_response(requests.codes.ok, json=data)

        history = finder.get_release_history()
        self.assertEqual(
            ['4.0.2', '5.1.0.RELEASE'],
            [item['version'] for item in history],
        )

    def test_get_release_history_raises_when_request_fails(self):
        finder = self.make_finder(name=self.factory.make_string())
        self.patch_get_with_response(requests.codes.bad_request)
        self.assertRaises(
            exceptions.SourceNotFound,
            finder.get_release_history,
        )

    def test_get_release_history_raises_when_request_times_out(self):
        finder = self.make_finder(name=self.factory.make_string())
        self.patch(
            finder, 'get_url'
        ).side_effect = requests.exceptions.ReadTimeout
        self.assertRaises(
            exceptions.SourceNotFound,
            finder.get_release_history,
        )

    def test_get_release_history_raises_when_docs_filtered(self):
        finder = self.make_finder(name=self.factory.make_string())
        data = {
            'response': {
                'docs': [
                    {'v': ''},
                    {'v': ''},
                ]
            }
        }
        self.patch_get_with_response(requests.codes.ok, json=data)
        self.assertRaises(
            exceptions.SourceNotFound,
            finder.get_release_history,
        )

    def test_get_release_history_uses_group_id(self):
        name = self.factory.make_string()
        group_id = self.factory.make_string()
        finder = java.JavaFinder(
            name,
            self.factory.make_string(),
            SourceType.java,
            group_id=group_id,
        )
        data = {'response': {'docs': [{'v': '1.0.0', 'timestamp': 1000}]}}
        get = self.patch_get_with_response(requests.codes.ok, json=data)

        finder.get_release_history()
        call_args = get.call_args
        query = call_args.kwargs['params']['q']
        self.assertEqual(
            f'g:{java._solr_literal(group_id)} AND '
            f'a:{java._solr_literal(name)} l:sources',
            query,
        )


class TestNPMDiscoveredSource(base.TestCase):
    def make_discovered_source(self, url=None):
        if url is None:
            url = self.factory.make_url()
        return java.JavaDiscoveredSource([url])

    def test_repr(self):
        url = self.factory.make_url()
        jds = self.make_discovered_source(url)
        self.assertEqual(url, repr(jds))

    def test_make_archive(self):
        jds = self.make_discovered_source()
        self.assertEqual(jds.make_archive, jds.remote_url_is_archive)
