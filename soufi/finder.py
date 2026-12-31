# Copyright (c) 2021-2023 Cisco Systems, Inc. and its affiliates
# All rights reserved.

import abc
import contextlib
import enum
import importlib
import pathlib
import pkgutil
import sys
import tarfile
import tempfile
import textwrap
from inspect import isclass
from multiprocessing import Process, Queue
from typing import (
    Any,
    BinaryIO,
    Callable,
    ContextManager,
    Iterable,
    Mapping,
    Union,
)
from urllib.parse import urlencode

import requests
from dogpile.cache import make_region

from soufi import exceptions

DEFAULT_TIMEOUT = 30  # seconds


@enum.unique
class SourceType(enum.Enum):
    os = "os"
    python = "python"
    npm = "npm"
    gem = "gem"
    java = "java"
    go = "go"
    nuget = "nuget"
    crate = "crate"
    phppecl = "phppecl"
    phpcomposer = "phpcomposer"


@enum.unique
class Distro(enum.Enum):
    debian = "debian"
    ubuntu = "ubuntu"
    rhel = "rhel"
    fedora = "fedora"
    centos = "centos"
    alpine = "alpine"
    photon = "photon"
    almalinux = "almalinux"


class DiscoveredSource(metaclass=abc.ABCMeta):
    """Base class for all objects implementing a discovered source."""

    # The default 'make_archive' produces .tar.xz files. Override as
    # necessary if make_archive is also overridden.
    archive_extension = '.tar.xz'

    def __init__(
        self,
        urls: Iterable[str],
        timeout: int = DEFAULT_TIMEOUT,
        discovery_path: str = None,
    ):
        self._urls = urls
        self.timeout = timeout
        # Finders may describe how a source was located for callers that need
        # to report or inspect the discovery method.
        self.discovery_path = discovery_path

    @property
    def urls(self):
        return self._urls

    @contextlib.contextmanager
    def make_archive(self) -> ContextManager[BinaryIO]:
        """Make a context manager to a tar archive of all the source URLs.

        Yields a binary file object to the tar archive.

        Any downloaded files are removed after the IO stream is closed by
        exiting this context manager, so it is the caller's responsibility to
        save the stream as necessary.
        """
        # The temp dir is cleaned up once the context manager exits.
        with tempfile.TemporaryDirectory() as target_dir:
            tarfile_fd, tarfile_name = tempfile.mkstemp(dir=target_dir)
            with tarfile.open(name=tarfile_name, mode='w:xz') as tar:
                self.populate_archive(target_dir, tar)
            with open(tarfile_name, 'rb') as fd:
                yield fd

    @contextlib.contextmanager
    def remote_url_is_archive(self) -> ContextManager[BinaryIO]:
        """Replace make_archive when remote URL is already an archive.

        In the case where the URL found for the source is already an archive,
        derived classes can replace the make_archive function with this one
        instead, and it will simply download the remote archive and
        yield its file instead of making a new archive.

        The derived class should do something such as::

            class MyDiscoveredSource(DiscoveredSource):

                make_archive = DiscoveredSource.remote_url_is_archive

                ...

        and define `populate_archive` as a no-op.
        """
        with tempfile.TemporaryDirectory() as target_dir:
            [url] = self.urls
            _, download_file_name = url.rsplit('/', 1)
            tarfile_name = self.download_file(
                target_dir, download_file_name, url
            )
            with open(tarfile_name, 'rb') as fd:
                yield fd

    @abc.abstractmethod
    def populate_archive(self, temp_dir: str, tar: tarfile.TarFile):
        """Populate a TarFile object with downloaded files.

        Derived classes must implement this method.

        :param temp_dir: Name of pre-made temp directory into which the URL
            files can be downloaded.
        :param tar: TarFile object into which the files must be added.
        """
        raise NotImplementedError  # pragma: no cover

    def download_file(
        self,
        target_dir: str,
        target_name: str,
        url: str,
    ) -> pathlib.Path:
        """Download a file from a URL and place it in a directory.

        Stream-downloads file from <url> and places it as a file named
        <target_name> inside <target_dir>.

        May be called by derived classes to help retrieve files.

        Returns the Path object to the new file.

        Raises a DownloadError upon problems retrieving the remote file.

        NOTE: No decoding is performed on the file, it is saved as raw.
        """
        tmp_file_name = pathlib.Path(target_dir) / target_name
        with requests.get(url, stream=True, timeout=self.timeout) as response:
            try:
                response.raise_for_status()
            except requests.exceptions.HTTPError as e:
                raise exceptions.DownloadError(e)
            with open(tmp_file_name, 'wb') as f:
                # Setting chunk_size to None reads whatever size the
                # chunk is as data chunks arrive. This avoids reading
                # the whole file into memory.
                for chunk in response.iter_content(chunk_size=None):
                    f.write(chunk)
        return tmp_file_name

    def reset_tarinfo(self, tarinfo: tarfile.TarInfo) -> tarfile.TarInfo:
        """Filter to reset TarInfo fields to remove user details.

        Use as the `filter` parameter to TarFile.add() when populating the
        tar archive.
        """
        tarinfo.uid = tarinfo.gid = 0
        tarinfo.uname = tarinfo.gname = "root"
        return tarinfo


class SourceFinder(metaclass=abc.ABCMeta):
    """Base class for all objects that implement source finding.

    :param name: Name of the source package to find
    :param version: Version of the source package to find
    :param s_type: A SourceType indicating the type of package
    :param cache_backend: A string containing the name of a registered
        dogpile.cache backend.  This is highly useful when reusing
        finders to locate multiple sources from the same set of repos.
        Default: `dogpile.cache.null`, or no caching.
    :param cache_args: An iterable of arguments to use when initializing the
        cache.

    These options may be left unspecified if required and the call to
    `find()` should then specify any that were not passed to `__init__`.
    """

    timeout = DEFAULT_TIMEOUT

    @property
    @abc.abstractmethod
    def distro(self) -> Union[Distro, str]:
        raise NotImplementedError  # pragma: no cover

    def __init__(
        self,
        name: str = None,
        version: str = None,
        s_type: SourceType = None,
        cache_backend: str = 'dogpile.cache.null',
        cache_args: Mapping[str, Any] = None,
        cache_ttl: int = None,
        timeout: int = DEFAULT_TIMEOUT,
    ):
        self.name = name
        self.version = version
        self.s_type = s_type
        self.timeout = timeout
        self.cache_ttl = cache_ttl

        self._cache = make_region(
            key_mangler=lambda key: 'soufi/' + key
        ).configure(cache_backend, arguments=cache_args)

    def find(
        self, name: str = None, version: str = None, s_type: SourceType = None
    ):
        """Find source and return a DiscoveredSource instance.

        :param name: Name of the source package to find
        :param version: Version of the source package to find
        :param s_type: A SourceType indicating the type of package

        These options may be left unspecified if required and will default
        to the values passed in the constructor. Any value specified here will
        override the value passed in the constructor.
        """
        if name is not None:
            self.name = name
        if version is not None:
            self.version = version
        if s_type is not None:
            self.s_type = s_type

        if None in (self.name, self.version, self.s_type):
            raise ValueError(
                "All of name, version and s_type must have a value"
            )
        return self._find()

    def get_release_history(self, name: str = None, s_type: SourceType = None):
        """Return release history for a package type/name.

        :param name: Name of the source package
        :param s_type: A SourceType indicating the type of package
        :return: Iterable of dicts with at least `version`.
        """
        if name is not None:
            self.name = name
        if s_type is not None:
            self.s_type = s_type
        if None in (self.name, self.s_type):
            raise ValueError("Both of name and s_type must have a value")
        return self._get_release_history()

    def _get_release_history(self):
        raise NotImplementedError

    def _cache_get_or_create(
        self,
        key: str,
        creator: Callable[[], Any],
        expiration_time: int = None,
    ):
        ttl = self.cache_ttl if expiration_time is None else expiration_time
        kwargs = {}
        if ttl is not None:
            kwargs['expiration_time'] = ttl
        return self._cache.get_or_create(key, creator, **kwargs)

    # Use this wrapper for doing HTTP HEAD requests, as it will swallow
    # Timeout exceptions, but cache other lookups.
    def test_url(self, url, **kwargs):
        """Test if the given URL is valid.  Caches the result.

        Intended for use by derived classes that need to interact with
        public resources when doing lookups, to reduce traffic.
        """
        try:
            return self._head_url(url, **kwargs)
        except requests.exceptions.Timeout:
            return False

    def _head_url(self, url, **kwargs):
        def inner():
            response = requests.head(
                url, timeout=self.timeout, allow_redirects=True, **kwargs
            )
            if response.status_code == requests.codes.not_allowed:
                # HEAD not available; we can try to download it instead and
                # abort before starting the stream.
                response = requests.get(
                    url, stream=True, timeout=self.timeout, **kwargs
                )
                response.close()

            if response.status_code != requests.codes.ok:
                return None
            return response

        key = url
        if 'params' in kwargs:
            key += f"?{urlencode(kwargs['params'], doseq=True)}"
        return self._cache_get_or_create(f"head-{key}", inner)

    def get_url(self, url, **kwargs):
        """Fetch the contents of the given URL and cache/return the result.

        Intended for use by derived classes that need to interact with
        public resources when doing lookups, to reduce traffic.
        """

        def inner():
            response = requests.get(url, timeout=self.timeout, **kwargs)
            if response.status_code != requests.codes.ok:
                raise exceptions.DownloadError(response.reason)
            return response

        key = url
        if 'params' in kwargs:
            key += f"?{urlencode(kwargs['params'], doseq=True)}"
        return self._cache_get_or_create(f"get-{key}", inner)

    @abc.abstractmethod
    def _find(self) -> DiscoveredSource:
        raise NotImplementedError  # pragma: no cover


class FinderFactory:
    """Factory singleton to return Finder objects.

    Once instantiated, call as:
        factory('<type>', arg1, arg2...)
    Where <type> is a known Finder type (e.g. 'ubuntu') and the rest of the
    args/kwargs are passed directly to the Finder's __init__.
    """

    def __init__(self):
        self._finders = dict()
        # TODO: Make this path configurable.
        import soufi.finders

        for _, module, _ in pkgutil.iter_modules(soufi.finders.__path__):
            mod = importlib.import_module(f"soufi.finders.{module}")
            for _name, obj in mod.__dict__.items():
                if (
                    isclass(obj)
                    and issubclass(obj, SourceFinder)
                    and not hasattr(obj.distro, '__isabstractmethod__')
                ):
                    # Add class object to our dict.
                    self._finders[obj.distro] = obj

    def __call__(
        self, distro: Union[Distro, str], *args, **kwargs
    ) -> SourceFinder:
        return self._finders[distro](*args, **kwargs)

    @property
    def supported_types(self):
        """Return a list of known Finder types."""
        return list(self._finders.keys())


factory = FinderFactory()


def do_task(target, *args):
    """Run the target callable in a subprocess and return its response."""
    queue = Queue()
    process = Process(target=target, args=(queue,) + args)
    try:
        process.start()
    except RuntimeError as e:
        if 'not using fork' in str(e):
            sys.exit(
                textwrap.dedent(
                    """
                FATAL: Running this finder directly from the global scope is
                not supported on this platform.  To use this finder, call it
                instead from the main module, e.g.:

                   if __name__ == '__main__':
                       soufi.finder.factory(*args, **kwargs).find()

                Aborting."""
                )
            )
        raise
    # We don't want to wait *forever*, but jobs can take several minutes to
    # complete, so wait a relatively long time
    response = queue.get(timeout=600)
    if process.is_alive():
        process.terminate()
    # re-raise exceptions thrown in child processes; this should keep them
    # from getting cached
    if response and isinstance(response[0], Exception):
        raise response[0]
    return response
