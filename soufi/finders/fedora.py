import re

from bs4 import BeautifulSoup

from soufi import finder
from soufi.finders import yum


class FedoraFinder(yum.YumFinder):
    """Look up source RPMs in Fedora releases, updates or private mirrors.

    repos selects trees below each mirror root in repodirs. Explicit
    source_repos and binary_repos override discovery for their side.
    """

    distro = finder.Distro.fedora.value

    def __init__(self, *args, repos=None, repodirs=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.repos = repos or ('releases', 'updates')
        self.repodirs = repodirs or (
            'https://dl.fedoraproject.org/pub/fedora/linux',
        )

    def _releases(self, root):
        # An RPM release such as 1.fc42 identifies the Fedora release.
        match = re.search(r'\.fc(\d+)\b', self.version or '')
        if match:
            return [match.group(1)]
        index = self.get_url(f'{root}/releases/')
        soup = BeautifulSoup(index.text, 'html.parser')
        versions = {
            link['href'].strip('/')
            for link in soup.find_all('a', href=re.compile(r'^\d+/$'))
        }
        return sorted(versions, key=int, reverse=True)

    def _repos(self, source):
        for mirror in self.repodirs:
            root = mirror.rstrip('/')
            for release in self._releases(root):
                for repo in self.repos:
                    path = f'{root}/{repo}/{release}/Everything'
                    if source:
                        url = f'{path}/source/tree/'
                    elif repo == 'releases':
                        url = f'{path}/x86_64/os/'
                    else:
                        url = f'{path}/x86_64/'
                    if self.test_url(url + 'repodata/repomd.xml'):
                        yield url

    def get_source_repos(self):
        return self._repos(source=True)

    def get_binary_repos(self):
        return self._repos(source=False)
