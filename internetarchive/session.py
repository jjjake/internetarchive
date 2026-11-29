#
# The internetarchive module is a Python/CLI interface to Archive.org.
#
# Copyright (C) 2012-2026 Internet Archive
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""
internetarchive.session
~~~~~~~~~~~~~~~~~~~~~~~

This module provides an ArchiveSession object to manage and persist
settings across the internetarchive package.

:copyright: (C) 2012-2024 by Internet Archive.
:license: AGPL 3, see LICENSE for more details.
"""

from __future__ import annotations

import locale
import logging
import os
import platform
import socket
import sys
import threading
import warnings
from collections.abc import Iterable, Iterator, Mapping, MutableMapping
from urllib.parse import unquote, urlparse

import requests
import requests.sessions
from requests import Response
from requests.adapters import HTTPAdapter
from requests.cookies import create_cookie
from requests.exceptions import RequestException
from requests.utils import default_headers
from urllib3 import Retry

from internetarchive import __version__, auth, catalog
from internetarchive.config import get_config
from internetarchive.item import Collection, Item
from internetarchive.search import Search
from internetarchive.utils import parse_dict_cookies, reraise_modify

logger = logging.getLogger(__name__)

_ORIGINAL_SOCKET_CONNECT = socket.socket.connect
_SOCKET_ALREADY_PATCHED = False
_active_session_local = threading.local()  # shared thread-local for all sessions


def _with_extended_err(params):
    """Return a copy of ``params`` with ``extended_err=1`` added.

    Accepts any form :mod:`requests` takes for ``params``: ``None``, a
    mapping, a sequence of ``(key, value)`` pairs, or a query string. If the
    caller already set ``extended_err``, its value is kept. The input is not
    modified.

    :param params: Query parameters supplied by the caller.

    :returns: Query parameters including ``extended_err``.
    """
    if params is None:
        return {'extended_err': 1}
    if isinstance(params, Mapping):
        return {'extended_err': 1, **params}
    if isinstance(params, (str, bytes)):
        text = params.decode() if isinstance(params, bytes) else params
        if any(p.split('=', 1)[0] == 'extended_err' for p in text.split('&')):
            return text
        return f'{text}&extended_err=1' if text else 'extended_err=1'
    pairs = list(params)
    if any(k == 'extended_err' for k, _ in pairs):
        return pairs
    return [*pairs, ('extended_err', 1)]


class ArchiveSession(requests.sessions.Session):
    """The :class:`ArchiveSession <internetarchive.ArchiveSession>`
    object collects together useful functionality from `internetarchive`
    as well as important data such as configuration information and
    credentials.  It is subclassed from
    :class:`requests.Session <requests.Session>`.

    Usage::

        >>> from internetarchive import ArchiveSession
        >>> s = ArchiveSession()
        >>> item = s.get_item('nasa')
        Collection(identifier='nasa', exists=True)
    """

    ITEM_MEDIATYPE_TABLE = {  # noqa: RUF012
        'collection': Collection,
    }

    def __init__(
        self,
        config: Mapping | None = None,
        config_file: str = "",
        debug: bool = False,
        http_adapter_kwargs: MutableMapping | None = None,
    ):
        """Initialize :class:`ArchiveSession <ArchiveSession>` object with config.

        :param config: A config dict used for initializing the
                       :class:`ArchiveSession <ArchiveSession>` object.
                       Supports the following keys in the ``general`` section:

                       - ``user_agent_suffix``: Custom string to append to the default
                         User-Agent. The default (including access key) is always sent.
                       - ``secure``: Use HTTPS (default: True).
                       - ``host``: Host to connect to (default: archive.org).

        :param config_file: Path to config file used for initializing the
                            :class:`ArchiveSession <ArchiveSession>` object.

        :param http_adapter_kwargs: Keyword arguments used to initialize the
                                    :class:`requests.adapters.HTTPAdapter <HTTPAdapter>`
                                    object.

        :returns: :class:`ArchiveSession` object.
        """
        super().__init__()
        http_adapter_kwargs = http_adapter_kwargs or {}
        debug = bool(debug)

        self.config = get_config(config, config_file)
        self.config_file = config_file
        for ck, cv in self.config.get('cookies', {}).items():
            raw_cookie = f'{ck}={cv}'
            cookie_dict = parse_dict_cookies(raw_cookie)
            if not cookie_dict.get(ck):
                continue
            cookie = create_cookie(
                ck,
                cookie_dict[ck],
                domain=cookie_dict.get('domain', '.archive.org'),
                path=cookie_dict.get('path', '/'),
            )
            self.cookies.set_cookie(cookie)

        self.secure: bool = self.config.get('general', {}).get('secure', True)
        self.host: str = self.config.get('general', {}).get('host', 'archive.org')
        if 'archive.org' not in self.host:
            self.host += '.archive.org'
        self.protocol = 'https:' if self.secure else 'http:'
        user_email = self.config.get('cookies', {}).get('logged-in-user')
        if user_email:
            user_email = user_email.split(';')[0]
            user_email = unquote(user_email)
        self.user_email: str = user_email
        self.access_key: str = self.config.get('s3', {}).get('access')
        self.secret_key: str = self.config.get('s3', {}).get('secret')
        self.http_adapter_kwargs: MutableMapping = dict(http_adapter_kwargs or {})
        self._http_adapter_settings = {}

        self.headers = default_headers()  # type: ignore[assignment]
        default_user_agent = self._get_user_agent_string()
        user_agent_suffix = self.config.get('general', {}).get('user_agent_suffix')
        if user_agent_suffix:
            self.headers.update(
                {'User-Agent': f'{default_user_agent} {user_agent_suffix}'}
            )
        else:
            self.headers.update({'User-Agent': default_user_agent})
        self.headers.update({'Connection': 'close'})

        self.mount_http_adapter()

        logging_config = self.config.get('logging', {})
        if logging_config.get('level'):
            if logging_config.get('log_to_stdout'):
                self.set_stream_logger(logging_config.get('level', 'NOTSET'))
                if debug or (logger.level <= 10):
                    self.set_stream_logger(
                        logging_config.get('level', 'NOTSET'), "urllib3"
                    )
            else:
                self.set_file_logger(
                    logging_config.get('level', 'NOTSET'),
                    logging_config.get('file', 'internetarchive.log'),
                )
                if debug or (logger.level <= 10):
                    self.set_file_logger(
                        logging_config.get('level', 'NOTSET'),
                        logging_config.get('file', 'internetarchive.log'),
                        'urllib3',
                    )

        # Monkey-patch socket.connect only once.  The guard prevents re-patching on every
        # ArchiveSession instantiation.  Without it, each new session would re-capture
        # socket.socket.connect — which is by then already the instrumented version — as
        # its "_original", producing infinite mutual recursion the first time a socket is used.
        global _SOCKET_ALREADY_PATCHED
        if not _SOCKET_ALREADY_PATCHED:

            def instrumented_connect(sock, address):
                # _ORIGINAL_SOCKET_CONNECT is the real unpatched method, captured at
                # module import time.  Calling it directly (not via self) guarantees
                # we never end up calling the patched version accidentally.
                result = _ORIGINAL_SOCKET_CONNECT(sock, address)
                try:
                    src_ip, src_port = sock.getsockname()
                    dst_ip, dst_port = address
                    _active_session_local.info = {
                        'src': f"{src_ip}:{src_port}",
                        'dst': f"{dst_ip}:{dst_port}",
                        'src_ip': src_ip,
                        'src_port': src_port,
                        'dst_ip': dst_ip,
                        'dst_port': dst_port,
                    }
                except Exception:
                    _active_session_local.info = {}
                return result

            socket.socket.connect = instrumented_connect  # type: ignore[method-assign]
            _SOCKET_ALREADY_PATCHED = True

    def get_connection_info(self) -> dict:
        """Get connection info for the current thread.

        Returns diagnostic information about the most recent socket connection
        made by this thread, useful for debugging connection issues.

        :returns: A dict containing connection details:
                  - ``src``: Source IP:port string
                  - ``dst``: Destination IP:port string
                  - ``src_ip``: Source IP address
                  - ``src_port``: Source port number
                  - ``dst_ip``: Destination IP address
                  - ``dst_port``: Destination port number

                  Returns an empty dict if no connection info is available.
        """
        return getattr(_active_session_local, 'info', {})

    def _get_user_agent_string(self) -> str:
        """Generate a User-Agent string to be sent with every request."""
        uname = platform.uname()
        try:
            lang = locale.getlocale()[0][:2]  # type: ignore
        except Exception:
            lang = ''
        py_version = '{}.{}.{}'.format(*sys.version_info)
        return (
            f'internetarchive/{__version__} '
            f'({uname[0]} {uname[-1]}; N; {lang}; {self.access_key}) '
            f'Python/{py_version}'
        )

    def rebuild_auth(self, prepared_request, response):
        """Rebuild authentication for redirects, except for archive.org URLs.

        This override prevents stripping authentication headers when following
        redirects to archive.org or one of its subdomains (the hostname is
        compared, so look-alike hosts such as ``evilarchive.org`` do not
        match). For other domains, the default
        requests behavior is used (which removes auth headers on redirect
        to a different host for security).

        :param prepared_request: The redirected request being prepared.
        :param response: The response that triggered the redirect.
        """
        host = urlparse(prepared_request.url).hostname or ''
        if host == 'archive.org' or host.endswith('.archive.org'):
            return
        super().rebuild_auth(prepared_request, response)

    def mount_http_adapter(
        self,
        protocol: str | None = None,
        max_retries: int | None = None,
        status_forcelist: list | None = None,
        host: str | None = None,
    ) -> None:
        """Mount an HTTP adapter to the
        :class:`ArchiveSession <ArchiveSession>` object.

        :param protocol: HTTP protocol to mount your adapter to (e.g. 'https://').

        :param max_retries: The number of times to retry a failed request.
                            This can also be an `urllib3.Retry` object.

        :param status_forcelist: A list of status codes (as int's) to retry on.

        :param host: The host to mount your adapter to.
        """
        protocol = protocol or self.protocol
        host = host or self.host
        options = dict(self.http_adapter_kwargs)
        if max_retries is None:
            max_retries = options.get('max_retries', 3)

        if status_forcelist is None:
            status_forcelist = [429, 500, 501, 502, 503, 504]
        if max_retries and isinstance(max_retries, (int, float)):
            options['max_retries'] = Retry(
                total=max_retries,
                connect=max_retries,
                read=max_retries,
                redirect=False,
                allowed_methods=["POST", "HEAD", "GET", "OPTIONS"],
                status_forcelist=status_forcelist,
                backoff_factor=1,
                respect_retry_after_header=True,
            )

        else:
            options['max_retries'] = max_retries

        prefix = f'{protocol}//{host}'
        settings = dict(options)
        retries = settings.pop('max_retries')
        retry = Retry(0, read=False) if retries == 0 else Retry.from_int(retries)
        previous = self._http_adapter_settings.get(prefix)
        adapter = self.adapters.get(prefix)
        if previous is not None and adapter is previous[0] and settings == previous[1]:
            current = adapter.max_retries
            if current is retry or (
                type(current) is Retry and type(retry) is Retry
                and vars(current) == vars(retry)
            ):
                return

        max_retries_adapter = HTTPAdapter(**options)
        self.mount(prefix, max_retries_adapter)
        self._http_adapter_settings[prefix] = (max_retries_adapter, settings)
        if previous is not None and previous[0] not in self.adapters.values():
            previous[0].close()

    def set_file_logger(
        self, log_level: str, path: str, logger_name: str = 'internetarchive'
    ) -> None:
        """Convenience function to quickly configure any level of
        logging to a file.

        :param log_level: A log level as specified in the `logging` module.

        :param path: Path to the log file. The file will be created if it doesn't already
                     exist.

        :param logger_name: The name of the logger.
        """
        _log_level = {
            'CRITICAL': 50,
            'ERROR': 40,
            'WARNING': 30,
            'INFO': 20,
            'DEBUG': 10,
            'NOTSET': 0,
        }

        log_format = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'

        _log = logging.getLogger(logger_name)
        _log.setLevel(logging.DEBUG)

        fh = logging.FileHandler(path, encoding='utf-8')
        fh.setLevel(_log_level[log_level])

        formatter = logging.Formatter(log_format)
        fh.setFormatter(formatter)

        _log.addHandler(fh)

    def set_stream_logger(
        self, log_level: str, logger_name: str = 'internetarchive'
    ) -> None:
        """Convenience function to quickly configure any level of
        logging to a stream (stdout).

        :param log_level: A log level as specified in the `logging` module.

        :param logger_name: The name of the logger.
        """
        _log_level = {
            'CRITICAL': 50,
            'ERROR': 40,
            'WARNING': 30,
            'INFO': 20,
            'DEBUG': 10,
            'NOTSET': 0,
        }

        log_format = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'

        _log = logging.getLogger(logger_name)
        _log.setLevel(logging.DEBUG)

        sh = logging.StreamHandler(stream=sys.stdout)
        sh.setLevel(_log_level[log_level])

        formatter = logging.Formatter(log_format)
        sh.setFormatter(formatter)

        _log.addHandler(sh)

    def whoami(self) -> str:
        """Return the logged-in user email address.

        :returns: The logged-in user email address.
        """
        u = 'https://archive.org/services/user.php'
        p = {'op': 'whoami'}

        # Do not use self/Session.get() here,
        # to make sure S3 keys are used for validation -- not cookies.
        r = requests.get(
            u, params=p, auth=auth.S3Auth(self.access_key, self.secret_key), timeout=12
        )

        return r.json()

    def get_item(
        self,
        identifier: str,
        item_metadata: Mapping | None = None,
        request_kwargs: MutableMapping | None = None,
    ):
        """A method for creating :class:`internetarchive.Item <Item>` and
        :class:`internetarchive.Collection <Collection>` objects.

        :param identifier: A globally unique Archive.org identifier.

        :param item_metadata: A metadata dict used to initialize the Item or
                              Collection object. Metadata will automatically be retrieved
                              from Archive.org if nothing is provided.

        :param request_kwargs: Keyword arguments to be used in
                                    :meth:`requests.sessions.Session.get` request.
        """
        request_kwargs = request_kwargs or {}
        if not item_metadata:
            logger.debug(f'no metadata provided for "{identifier}", retrieving now.')
            item_metadata = self.get_metadata(identifier, request_kwargs) or {}
        mediatype = item_metadata.get('metadata', {}).get('mediatype')
        try:
            item_class = self.ITEM_MEDIATYPE_TABLE.get(mediatype, Item)
        except TypeError:
            item_class = Item
        return item_class(self, identifier, item_metadata)

    def get_metadata(
        self, identifier: str, request_kwargs: MutableMapping | None = None
    ):
        """Get an item's metadata from the `Metadata API
        <https://archive.org/developers/md-read.html>`__

        The request always carries ``extended_err=1``, merged into any
        ``params`` in ``request_kwargs`` (a caller-supplied ``extended_err``
        is left as given). With it, an identifier that was never created
        returns ``{}``, and one that exists or existed but cannot be served
        returns ``{"error": "<text>", "errcode": <int>}`` instead of ``{}``.
        A normal item's response is unchanged.

        :param identifier: Globally unique Archive.org identifier.

        :param request_kwargs: Keyword arguments passed to
                               :meth:`requests.Session.get`. Not modified.

        :returns: Metadata API response.

        :raises requests.exceptions.RequestException: If the request fails
                                                     or returns an HTTP error.
        """
        request_kwargs = dict(request_kwargs or {})
        request_kwargs['params'] = _with_extended_err(request_kwargs.get('params'))
        url = f'{self.protocol}//{self.host}/metadata/{identifier}'
        if 'timeout' not in request_kwargs:
            request_kwargs['timeout'] = 12
        try:
            if self.access_key and self.secret_key:
                s3_auth = auth.S3Auth(self.access_key, self.secret_key)
            else:
                s3_auth = None
            resp = self.get(url, auth=s3_auth, **request_kwargs)
            resp.raise_for_status()
        except Exception as exc:
            error_msg = f'Error retrieving metadata from {url}, {exc}'
            logger.error(error_msg)
            raise type(exc)(error_msg)
        return resp.json()

    def search_items(
        self,
        query: str,
        fields: Iterable[str] | None = None,
        sorts: Iterable[str] | None = None,
        params: Mapping | None = None,
        full_text_search: bool = False,
        dsl_fts: bool = False,
        request_kwargs: Mapping | None = None,
        max_retries: int | Retry | None = None,
    ) -> Search:
        """Search for items on Archive.org.

        :param query: The Archive.org search query to yield results for. Refer to
                      https://archive.org/advancedsearch.php#raw for help formatting your
                      query.

        :param fields: The metadata fields to return in the search results.

        :param params: The URL parameters to send with each request sent to the
                       Archive.org Advancedsearch Api.

        :param full_text_search: Beta support for querying the archive.org
                                 Full Text Search API [default: False].

        :param dsl_fts: Beta support for querying the archive.org Full Text
                        Search API in dsl (i.e. do not prepend ``!L `` to the
                        ``full_text_search`` query [default: False].

        :returns: A :class:`Search` object, yielding search results.
        """
        request_kwargs = request_kwargs or {}
        return Search(
            self,
            query,
            fields=fields,
            sorts=sorts,
            params=params,
            full_text_search=full_text_search,
            dsl_fts=dsl_fts,
            request_kwargs=request_kwargs,
            max_retries=max_retries,
        )

    def s3_is_overloaded(
        self, identifier=None, access_key=None, request_kwargs=None
    ) -> bool:
        """Check if IA-S3 is currently overloaded for the given access key.

        This is used to implement backoff/retry logic for uploads. When S3
        is overloaded, uploads should be delayed to avoid 503 errors.

        :param identifier: Optional item identifier (bucket) to check.
        :param access_key: Optional access key to check limits for.
                          Defaults to the session's access key.
        :param request_kwargs: Optional keyword arguments for the request.

        :returns: ``True`` if S3 is overloaded and uploads should be delayed,
                  ``False`` if uploads can proceed.
        """
        request_kwargs = request_kwargs or {}
        if 'timeout' not in request_kwargs:
            request_kwargs['timeout'] = 12

        u = f'{self.protocol}//s3.us.archive.org'
        p = {
            'check_limit': 1,
            'accesskey': access_key,
            'bucket': identifier,
        }
        r = self.get(u, params=p, **request_kwargs)
        try:
            j = r.json()
        except ValueError:
            return True
        return j.get('over_limit') != 0

    def get_tasks_api_rate_limit(
        self, cmd: str = 'derive.php', request_kwargs: dict | None = None
    ) -> dict:
        """Get the current rate limit status for the Tasks API.

        :param cmd: The task command to check rate limits for.
                   Defaults to ``'derive.php'``.
        :param request_kwargs: Optional keyword arguments for the request.

        :returns: A dict containing rate limit information from the Tasks API.
        """
        return catalog.Catalog(self, request_kwargs).get_rate_limit(cmd=cmd)

    def submit_task(
        self,
        identifier: str,
        cmd: str,
        comment: str = '',
        priority: int = 0,
        data: dict | None = None,
        headers: dict | None = None,
        reduced_priority: bool = False,
        request_kwargs: Mapping | None = None,
    ) -> requests.Response:
        """Submit an archive.org task.

        :param identifier: Item identifier.

        :param cmd: Task command to submit, see
                    `supported task commands
                    <https://archive.org/services/docs/api/tasks.html#supported-tasks>`_.

        :param comment: A reasonable explanation for why the
                        task is being submitted.

        :param priority: Task priority from 10 to -10
                         (default: 0).

        :param data: Extra POST data to submit with
                     the request. Refer to `Tasks API Request Entity
                     <https://archive.org/services/docs/api/tasks.html#request-entity>`_.

        :param headers: Add additional headers to request.

        :param reduced_priority: Submit your derive at a lower priority.
                                 This option is helpful to get around rate-limiting.
                                 Your task will more likely be accepted, but it might
                                 not run for a long time. Note that you still may be
                                 subject to rate-limiting. This is different than
                                 ``priority`` in that it will allow you to possibly
                                 avoid rate-limiting.

        :param request_kwargs: Keyword arguments to be used in
                               :meth:`requests.sessions.Session.post` request.

        :returns: :class:`requests.Response`
        """
        headers = headers or {}
        if reduced_priority:
            headers.update({'X-Accept-Reduced-Priority': '1'})
        return catalog.Catalog(self, request_kwargs).submit_task(
            identifier,
            cmd,
            comment=comment,
            priority=priority,
            data=data,
            headers=headers,
        )

    def rerun_task(
        self,
        task_id: str | int,
        data: dict | None = None,
        headers: dict | None = None,
        reduced_priority: bool = False,
        request_kwargs: Mapping | None = None,
    ) -> Response:
        """Rerun an archive.org task.

        :param task_id: The task id to rerun.

        :param data: Extra POST data to submit with
                     the request. Refer to `Tasks API Rerunning a Task
                     <https://archive.org/services/docs/api/tasks.html#rerunning-a-task>`__.

        :param headers: Add additional headers to request.

        :param reduced_priority: Submit your rerun at a lower priority.
                                 This option is helpful to get around rate-limiting.
                                 Your task will more likely be accepted, but it might
                                 not run for a long time. Note that you still may be
                                 subject to rate-limiting.

        :param request_kwargs: Keyword arguments to be used in
                               :meth:`requests.sessions.Session.post` request.

        :returns: :class:`requests.Response`
        """
        headers = headers or {}
        if reduced_priority:
            headers.update({'X-Accept-Reduced-Priority': '1'})
        return catalog.Catalog(self, request_kwargs).rerun_task(
            task_id,
            data=data,
            headers=headers,
        )

    def iter_history(
        self,
        identifier: str | None,
        params: dict | None = None,
        request_kwargs: Mapping | None = None,
    ) -> Iterable[catalog.CatalogTask]:
        """A generator that returns completed tasks.

        :param identifier: Item identifier.

        :param params: Query parameters, refer to
                       `Tasks API
                       <https://archive.org/services/docs/api/tasks.html>`_
                       for available parameters.

        :param request_kwargs: Keyword arguments to be used in
                               :meth:`requests.sessions.Session.get` request.

        :returns: An iterable of completed CatalogTasks.
        """
        params = params or {}
        params.update(
            {'identifier': identifier, 'catalog': 0, 'summary': 0, 'history': 1}
        )
        c = catalog.Catalog(self, request_kwargs)
        yield from c.iter_tasks(params)

    def iter_catalog(
        self,
        identifier: str | None = None,
        params: dict | None = None,
        request_kwargs: Mapping | None = None,
    ) -> Iterable[catalog.CatalogTask]:
        """A generator that returns queued or running tasks.

        :param identifier: Item identifier.

        :param params: Query parameters, refer to
                       `Tasks API
                       <https://archive.org/services/docs/api/tasks.html>`_
                       for available parameters.

        :param request_kwargs: Keyword arguments to be used in
                               :meth:`requests.sessions.Session.get` request.

        :returns: An iterable of queued or running CatalogTasks.
        """
        params = params or {}
        params.update(
            {'identifier': identifier, 'catalog': 1, 'summary': 0, 'history': 0}
        )
        c = catalog.Catalog(self, request_kwargs)
        yield from c.iter_tasks(params)

    def get_tasks_summary(
        self,
        identifier: str = "",
        params: dict | None = None,
        request_kwargs: Mapping | None = None,
    ) -> dict:
        """Get the total counts of catalog tasks meeting all criteria,
        organized by run status (queued, running, error, and paused).

        :param identifier: Item identifier.

        :param params: Query parameters, refer to
                       `Tasks API
                       <https://archive.org/services/docs/api/tasks.html>`_
                       for available parameters.

        :param request_kwargs: Keyword arguments to be used in
                               :meth:`requests.sessions.Session.get` request.

        :returns: Counts of catalog tasks meeting all criteria.
        """
        return catalog.Catalog(self, request_kwargs).get_summary(
            identifier=identifier, params=params
        )

    def get_tasks(
        self,
        identifier: str = "",
        params: dict | None = None,
        request_kwargs: Mapping | None = None,
    ) -> set[catalog.CatalogTask]:
        """Get a list of all tasks meeting all criteria.
        The list is ordered by submission time.

        :param identifier: The item identifier, if provided
                           will return tasks for only this item filtered by
                           other criteria provided in params.

        :param params: Query parameters, refer to
                       `Tasks API
                       <https://archive.org/services/docs/api/tasks.html>`_
                       for available parameters.

        :param request_kwargs: Keyword arguments to be used in
                               :meth:`requests.sessions.Session.get` request.

        :returns: A set of all tasks meeting all criteria.
        """
        params = params or {}
        if 'history' not in params:
            params['history'] = 1
        if 'catalog' not in params:
            params['catalog'] = 1
        return set(
            catalog.Catalog(self, request_kwargs).get_tasks(
                identifier=identifier, params=params
            )
        )

    def get_my_catalog(
        self, params: dict | None = None, request_kwargs: Mapping | None = None
    ) -> set[catalog.CatalogTask]:
        """Get all queued or running tasks.

        :param params: Query parameters, refer to
                       `Tasks API
                       <https://archive.org/services/docs/api/tasks.html>`_
                       for available parameters.

        :param request_kwargs: Keyword arguments to be used in
                               :meth:`requests.sessions.Session.get` request.

        :returns: A set of all queued or running tasks.
        """
        params = params or {}
        _params = {
            'submitter': self.user_email,
            'catalog': 1,
            'history': 0,
            'summary': 0,
        }
        params.update(_params)
        return self.get_tasks(params=params, request_kwargs=request_kwargs)

    def get_task_log(
        self,
        task_id: str | int,
        *,
        params: Mapping | None = None,
        request_kwargs: Mapping | None = None,
    ) -> str:
        """Get a task log.

        :param task_id: The task id for the task log you'd like to fetch.

        :param params: URL parameters to send with the request (e.g.
                       ``{'lines': 100}`` to fetch a truncated log).

        :param request_kwargs: Keyword arguments that
                               :py:class:`requests.Request` takes.

        :returns: The task log as a string.
        """
        return catalog.CatalogTask.get_task_log(
            task_id, self, params=params, request_kwargs=request_kwargs
        )

    def follow_task_log(
        self,
        task_id: str | int,
        *,
        lines: int | None = None,
        params: Mapping | None = None,
        request_kwargs: Mapping | None = None,
    ) -> Iterator[str]:
        """Follow a task log as it grows, ``tail -f`` style.

        Yields newly appended text as it appears, stopping when the task
        finishes. Transient request failures are retried for several
        consecutive polls before the error is raised.

        :param task_id: The task id to follow.

        :param lines: How much existing backlog to emit before following,
                      using Tasks API ``lines`` semantics: ``None`` = the
                      whole log, negative ``N`` = the last ``N`` lines, ``0`` =
                      none. A positive value (the head of the log) cannot be
                      followed and is rejected.

        :param params: Extra URL parameters forwarded to every task-log
                       request (do not pass the Tasks API ``lines`` parameter
                       here; use the ``lines`` argument instead).

        :param request_kwargs: Keyword arguments that
                               :py:class:`requests.Request` takes.

        :returns: An iterator of newly appended log text.

        :raises ValueError: If ``lines`` is positive.
        """
        return catalog.CatalogTask.follow_task_log(
            task_id, self, lines=lines, params=params, request_kwargs=request_kwargs
        )

    def send(self, request, **kwargs) -> Response:
        """Send a prepared request, handling HTTPS security warnings.

        Overrides :meth:`requests.Session.send` to catch and handle
        urllib3 warnings about insecure HTTPS connections.

        :param request: The :class:`PreparedRequest` to send.
        :param kwargs: Additional arguments passed to the parent ``send()`` method.
        :returns: The :class:`Response` object.
        :raises requests.exceptions.RequestException: If the platform has insecure
                                                      HTTPS configuration.
        """
        # Catch urllib3 warnings for HTTPS related errors.
        insecure = False
        with warnings.catch_warnings(record=True) as w:
            warnings.filterwarnings('always')
            try:
                r = super().send(request, **kwargs)
            except Exception as e:
                try:
                    reraise_modify(e, e.request.url, prepend=False)  # type: ignore
                except Exception:
                    logger.error(e)
                    raise e
            if self.protocol == 'http:':
                return r
            insecure_warnings = ['SNIMissingWarning', 'InsecurePlatformWarning']
            if w:
                for warning in w:
                    if any(x in str(warning) for x in insecure_warnings):
                        insecure = True
                        break
        if insecure:
            msg = (
                'You are attempting to make an HTTPS request on an insecure platform,'
                ' please see:\n\n\thttps://archive.org/services/docs/api'
                '/internetarchive/troubleshooting.html#https-issues\n'
            )
            raise RequestException(msg)
        return r
