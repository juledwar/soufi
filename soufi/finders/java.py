# Copyright (c) 2021 Cisco Systems, Inc. and its affiliates
# All rights reserved.


import logging
import re
from urllib.parse import quote, urlparse

import requests
from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

from soufi import exceptions, finder

MAVEN_SEARCH_URL = 'https://search.maven.org/solrsearch/select'
MAVEN_CENTRAL_SEARCH_URL = 'https://central.sonatype.com/solrsearch/select'
MAVEN_CENTRAL_URL = 'https://repo.maven.apache.org/maven2'
MAX_SOURCE_GROUPS_TO_PROBE = 5
GITHUB_HOSTS = ('github.com', 'www.github.com')
LOG = logging.getLogger(__name__)


def _parse_scm(value):
    """Return the parsed host and, for GitHub, the owner/repository."""
    if not value or _is_unresolved(value):
        return None, None
    value = value.strip()
    value = re.sub(r'^scm:[^:]+:', '', value)
    value = re.sub(r'^git\+', '', value)
    ssh = re.fullmatch(r'[^/@:\s]+@([^/:\s]+):(.*)', value)
    if ssh:
        host, path = ssh.groups()
        host = host.lower()
    else:
        try:
            parsed = urlparse(value)
            host, path = parsed.hostname, parsed.path
        except ValueError:
            return None, None
    if host not in GITHUB_HOSTS:
        return host, None

    path = path.strip('/')
    parts = path.split('/')
    if len(parts) < 2:
        return host, None
    owner, repository = parts[:2]
    if repository.endswith('.git'):
        repository = repository[:-4]
    if not all(
        re.fullmatch(r'[A-Za-z0-9_.-]+', part) for part in (owner, repository)
    ):
        return host, None
    return host, f'{owner}/{repository}'


def _github_repository(value):
    """Return owner/repository for a supported GitHub SCM URL."""
    return _parse_scm(value)[1]


def _child_text(parent, name):
    """Return a direct child value by local XML name, ignoring namespaces."""
    child = _child_element(parent, name)
    return (child.text or '').strip() if child is not None else ''


def _child_element(parent, name):
    """Return a direct child element by local XML name."""
    if parent is None:
        return None
    for child in parent:
        if child.tag.rsplit('}', 1)[-1] == name:
            return child
    return None


def _is_unresolved(value):
    """Identify Maven or Gradle style placeholders left in POM values."""
    return '${' in value or '@{' in value


def _solr_literal(value):
    """Quote and escape a literal term for the Solr standard query parser."""
    # Inside quotes, escape only the quote delimiter and the escape character.
    # The Central search endpoint treats other backslashes as literal text.
    escaped = str(value).replace('\\', '\\\\').replace('"', '\\"')
    return f'"{escaped}"'


def _maven_artifact_base(group_id, name, version):
    """Build the Maven Central URL before the artifact suffix."""
    parts = [*group_id.split('.'), name, version]
    if any(
        part in ('', '.', '..') or '/' in part or '\\' in part
        for part in parts
    ):
        return None
    path = '/'.join(quote(part, safe='') for part in parts)
    filename = quote(f'{name}-{version}', safe='')
    return f'{MAVEN_CENTRAL_URL}/{path}/{filename}'


class JavaFinder(finder.SourceFinder):
    """Find Java source JARs.

    Uses Maven Central search to find candidate groups when none is given.

    :param group_id: Optional Maven groupId that selects the publisher for
        both source JAR lookups and POM fallback.
    """

    distro = finder.SourceType.java.value

    def __init__(self, *args, group_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.group_id = group_id
        self.discovery_path = None

    def _find(self):
        source_url = self.get_source_url()
        return JavaDiscoveredSource(
            [source_url],
            timeout=self.timeout,
            discovery_path=self.discovery_path,
        )

    def _get_release_history(self):
        # Build query - if group_id is provided, filter by it to avoid
        # matching different artifacts with the same name.
        if self.group_id:
            query = (
                f'g:{_solr_literal(self.group_id)} AND '
                f'a:{_solr_literal(self.name)} l:sources'
            )
        else:
            query = f'a:{_solr_literal(self.name)} l:sources'
        params = dict(
            q=query,
            rows=200,
            core='gav',
            wt='json',
            sort='timestamp asc',
        )
        try:
            data = self.get_url(MAVEN_SEARCH_URL, params=params).json()
        except (
            exceptions.DownloadError,
            requests.exceptions.RequestException,
        ):
            raise exceptions.SourceNotFound

        docs = data.get('response', {}).get('docs', [])
        history = []
        seen = set()
        for doc in docs:
            version = doc.get('v')
            if not version or version in seen:
                continue
            seen.add(version)
            timestamp = doc.get('timestamp')
            if timestamp is not None:
                # Search returns timestamp in milliseconds since epoch.
                timestamp = f"{int(timestamp)}"
            history.append(
                {
                    'version': version,
                    'published_at': timestamp,
                }
            )

        if history == []:
            raise exceptions.SourceNotFound

        history.sort(
            key=lambda h: (
                h['published_at'] is not None,
                h['published_at'] or "",
            )
        )
        return history

    def get_source_url(self):
        """Find a source JAR, then try SCM metadata for an exact artifact."""
        if self.group_id:
            # Complete coordinates identify the repository paths directly.
            # Solr is only needed to discover candidate groups.
            return self._source_from_groups([self.group_id])

        query = (
            f'a:{_solr_literal(self.name)} AND '
            f'v:{_solr_literal(self.version)} AND l:sources'
        )
        data = self._search_maven(query)

        # Filter exact GAV results before considering any archive.
        source_records = [
            r
            for r in data.get('response', {}).get('docs', [])
            if self._matches_coordinates(r)
        ]
        source_groups = list(dict.fromkeys(r['g'] for r in source_records))

        if source_groups:
            return self._source_from_groups(source_groups)
        if data.get('response', {}).get('docs') and not source_records:
            LOG.info(
                'Rejecting Maven sources result for %s:%s: coordinates do '
                'not match the requested artifact',
                self.name,
                self.version,
            )
        # Search for the published artifact itself. Unlike the source-label
        # query, this can discover artifacts that do not publish a sources JAR.
        artifact_query = (
            f'a:{_solr_literal(self.name)} AND v:{_solr_literal(self.version)}'
        )
        artifact_data = self._search_maven(artifact_query)

        records = [
            r
            for r in artifact_data.get('response', {}).get('docs', [])
            if self._matches_coordinates(r)
        ]
        if artifact_data.get('response', {}).get('docs') and not records:
            LOG.info(
                'Rejecting Maven artifact results for %s:%s: no exact '
                'coordinate match',
                self.name,
                self.version,
            )
        artifact_groups = list(dict.fromkeys(r['g'] for r in records))
        if artifact_groups:
            return self._source_from_groups(artifact_groups)

        raise exceptions.SourceNotFound

    def _source_from_groups(self, groups):
        """Try published sources first and use the POM for a unique group."""
        source_url = self._find_sources_jar(groups)
        if source_url:
            return source_url
        if len(groups) > 1:
            LOG.info(
                'Rejecting ambiguous Maven POM fallback for %s:%s: '
                'specify group_id to choose among %s',
                self.name,
                self.version,
                ', '.join(groups),
            )
            raise exceptions.SourceNotFound
        source_url = self._source_from_pom(groups[0])
        if source_url:
            self.discovery_path = 'maven-pom-github-tag-archive'
            return source_url
        raise exceptions.SourceNotFound

    def _search_maven(self, query):
        """Return a Solr response for a Maven query or raise if unavailable."""
        # Solr can return unrelated records for a valid query with no hits, so
        # callers must still verify each returned coordinate.
        params = dict(q=query, rows=100, core='gav', wt='json')
        for url in (MAVEN_CENTRAL_SEARCH_URL, MAVEN_SEARCH_URL):
            try:
                return self.get_url(url, params=params).json()
            except (
                exceptions.DownloadError,
                requests.exceptions.RequestException,
            ) as error:
                LOG.info('Maven search failed at %s: %s', url, error)
        raise exceptions.SourceNotFound

    def _find_sources_jar(self, groups):
        """Try a bounded number of exact-coordinate source JAR candidates."""
        for group in groups[:MAX_SOURCE_GROUPS_TO_PROBE]:
            source_url = self._test_sources_jar(group)
            if source_url:
                self.discovery_path = 'maven-sources-jar'
                return source_url
        return None

    def _matches_coordinates(self, record):
        """Reject broad Maven results that do not match the requested GAV."""
        return (
            record.get('a') == self.name
            and record.get('v') == self.version
            and bool(record.get('g'))
        )

    def _test_sources_jar(self, group_id):
        base_url = _maven_artifact_base(group_id, self.name, self.version)
        if base_url is None:
            return None
        url = f'{base_url}-sources.jar'
        found = self.test_url(url)
        if not found:
            LOG.info('Maven sources JAR unavailable: %s', url)
        return found.url if found else None

    def _source_from_pom(self, group_id, parent_depth=0):
        base_url = _maven_artifact_base(group_id, self.name, self.version)
        if base_url is None:
            return None
        root = self._load_pom(f'{base_url}.pom')
        if root is None:
            return None
        return self._source_from_pom_root(
            root, group_id, group_id, parent_depth
        )

    def _load_pom(self, url):
        """Fetch and parse a POM, returning None when it cannot be used."""
        try:
            response = self.get_url(url)
            return ET.fromstring(response.content)
        except (
            exceptions.DownloadError,
            requests.exceptions.RequestException,
            ET.ParseError,
            DefusedXmlException,
            TypeError,
            ValueError,
        ):
            return None

    def _source_from_pom_root(
        self,
        root,
        group_id,
        artifact_group_id,
        parent_depth,
        artifact_tag=None,
    ):
        """Resolve a GitHub source archive from parsed Maven POM metadata."""

        scm_element = _child_element(root, 'scm')
        project_element = (
            root if root.tag.rsplit('}', 1)[-1] == 'project' else None
        )
        # The parent can supply the repository. Its tag describes its release.
        if parent_depth == 0:
            artifact_tag = _child_text(scm_element, 'tag')
        scm_value = (
            _child_text(scm_element, 'connection')
            or _child_text(scm_element, 'developerConnection')
            or _child_text(scm_element, 'url')
        )
        host, scm = _parse_scm(scm_value)
        # An explicit non-GitHub host is authoritative.
        if host and host not in GITHUB_HOSTS:
            LOG.info(
                'Rejecting Maven candidate %s:%s:%s: POM declares an '
                'unsupported SCM',
                group_id,
                self.name,
                self.version,
            )
            return None
        if not scm and parent_depth < 2:
            source_url = self._source_from_parent(
                root, artifact_group_id, parent_depth, artifact_tag
            )
            if source_url:
                return source_url
        # A project homepage is useful only when no usable SCM is declared.
        if not scm:
            scm = _github_repository(_child_text(project_element, 'url'))
        if not scm:
            LOG.info(
                'Rejecting Maven candidate %s:%s:%s: POM has no usable '
                'GitHub SCM',
                group_id,
                self.name,
                self.version,
            )
            return None

        return self._test_github_tags(scm, artifact_tag)

    def _source_from_parent(
        self, root, artifact_group_id, parent_depth, artifact_tag
    ):
        """Fetch a parent POM and resolve its SCM, up to the depth limit."""
        parent = _child_element(root, 'parent')
        group = _child_text(parent, 'groupId')
        artifact = _child_text(parent, 'artifactId')
        version = _child_text(parent, 'version')
        if not all((group, artifact, version)):
            return None
        # Parent SCM is a reasonable fallback only within the artifact's
        # Maven group hierarchy, not for unrelated framework parents.
        if not (
            artifact_group_id == group
            or artifact_group_id.startswith(f'{group}.')
        ):
            return None
        base_url = _maven_artifact_base(group, artifact, version)
        if base_url is None:
            return None
        parent_root = self._load_pom(f'{base_url}.pom')
        if parent_root is None:
            return None
        # Reuse the resolver for inherited SCM, with a small depth cap.
        return self._source_from_pom_root(
            parent_root,
            group,
            artifact_group_id,
            parent_depth + 1,
            artifact_tag,
        )

    def _test_github_tags(self, scm, tag):
        """Try explicit and version-based Git tags for a parsed Maven POM."""
        tags = []
        if (
            tag
            and not _is_unresolved(tag)
            and tag.upper() not in ('HEAD', 'TRUNK', 'MASTER', 'MAIN')
        ):
            tags.append(tag)
        tags.extend([f'v{self.version}', self.version])
        seen = set()
        for candidate in tags:
            if candidate in seen:
                continue
            seen.add(candidate)
            encoded_tag = quote(candidate, safe='')
            url = (
                f'https://codeload.github.com/{scm}/tar.gz/refs/tags/'
                f'{encoded_tag}'
            )
            found = self.test_url(url)
            if found:
                return found.url
            LOG.info(
                'Rejecting GitHub source archive candidate %s: not reachable',
                url,
            )
        return None


class JavaDiscoveredSource(finder.DiscoveredSource):
    """A discovered Java source package."""

    make_archive = finder.DiscoveredSource.remote_url_is_archive
    archive_extension = '.jar'

    def __init__(
        self, urls, timeout=finder.DEFAULT_TIMEOUT, discovery_path=None
    ):
        super().__init__(urls, timeout=timeout, discovery_path=discovery_path)
        if urls and urls[0].startswith('https://codeload.github.com/'):
            # GitHub codeload returns a tarball, unlike the Maven source JAR.
            self.archive_extension = '.tar.gz'

    def populate_archive(self, *args, **kwargs):  # pragma: no cover
        # Required by the base class but JARs are already ZIP files so there is
        # nothing to do.
        pass

    def __repr__(self):
        return self.urls[0]
