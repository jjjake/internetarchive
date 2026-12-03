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
internetarchive.search
~~~~~~~~~~~~~~~~~~~~~~

This module provides objects for interacting with the Archive.org
search engine.

:copyright: (C) 2012-2024 by Internet Archive.
:license: AGPL 3, see LICENSE for more details.
"""

import itertools
from logging import getLogger

from requests.exceptions import ReadTimeout

from internetarchive.auth import S3Auth

log = getLogger(__name__)


class Search:
    """This class represents an archive.org item search. You can use
    this class to search for Archive.org items using the advanced search
    engine.

    Usage::

        >>> from internetarchive.session import ArchiveSession
        >>> from internetarchive.search import Search
        >>> s = ArchiveSession()
        >>> search = Search(s, '(uploader:jake@archive.org)')
        >>> for result in search:
        ...     print(result['identifier'])
    """

    def __init__(
        self,
        archive_session,
        query,
        fields=None,
        sorts=None,
        params=None,
        full_text_search=None,
        dsl_fts=None,
        request_kwargs=None,
        max_retries=None,
    ):
        """Initialize a Search object.

        :param archive_session: An :class:`ArchiveSession` object.
        :param query: The search query string. Refer to
                     https://archive.org/advancedsearch.php#raw for query syntax.
        :param fields: List of metadata fields to return in search results.
                      Defaults to returning only the ``identifier`` field.
        :param sorts: List of sort fields (e.g., ``['downloads desc']``).
        :param params: Additional URL parameters for the search API.
        :param full_text_search: Enable full-text search (beta).
        :param dsl_fts: Use DSL mode for full-text search queries.
        :param request_kwargs: Keyword arguments passed to requests.
        :param max_retries: Maximum number of retries for failed requests.
                           Defaults to 5.
        """
        params = dict(params or {})

        self.session = archive_session
        self.dsl_fts = False if not dsl_fts else True
        if self.dsl_fts or full_text_search:
            self.fts = True
        else:
            self.fts = False
        self.query = query
        if self.fts and not self.dsl_fts:
            self.query = f'!L {self.query}'
        self.fields = list(fields or [])
        self.sorts = list(sorts or [])
        self.request_kwargs = dict(request_kwargs or {})
        self._num_found = None
        self.fts_url = f'{self.session.protocol}//be-api.us.archive.org/ia-pub-fts-api'
        self.scrape_url = (
            f'{self.session.protocol}//{self.session.host}/services/search/v1/scrape'
        )
        self.search_url = (
            f'{self.session.protocol}//{self.session.host}/advancedsearch.php'
        )
        if self.session.access_key and self.session.secret_key:
            self.auth = S3Auth(self.session.access_key, self.session.secret_key)
        else:
            self.auth = None
        self.max_retries = max_retries if max_retries is not None else 5

        # Initialize params.
        default_params = {'q': self.query}
        if 'page' not in params:
            if 'rows' in params:
                params['page'] = 1
            else:
                default_params['count'] = 10000
        else:
            default_params['output'] = 'json'
        # In the beta endpoint 'scope' was called 'index'.
        # Let's support both for a while.
        if 'index' in params:
            params['scope'] = params['index']
            del params['index']
        self.params = default_params.copy()
        self.params.update(params)

        # Set timeout.
        if 'timeout' not in self.request_kwargs:
            self.request_kwargs['timeout'] = 300

        # Set retries.
        self.session.mount_http_adapter(max_retries=self.max_retries)

    def __repr__(self):
        return f'Search(query={self.query!r})'

    def __iter__(self):
        return self.iter_as_results()

    def _advanced_search(self):
        params = self.params.copy()
        fields = list(self.fields)
        # Always return identifier.
        if 'identifier' not in fields:
            fields.append('identifier')
        for k, v in enumerate(fields):
            params[f'fl[{k}]'] = v

        for i, field in enumerate(self.sorts):
            params[f'sort[{i}]'] = field

        params['output'] = 'json'

        r = self.session.get(
            self.search_url, params=params, auth=self.auth, **self.request_kwargs
        )
        r.raise_for_status()
        j = r.json()
        if self._num_found is None and not j.get('error'):
            self._num_found = self._parse_total(j.get('response', {}).get('numFound'))
        if j.get('error'):
            yield j
        yield from j.get('response', {}).get('docs', [])

    def _scrape(self):
        params = self.params.copy()
        if self.fields:
            params['fields'] = ','.join(self.fields)
        if self.sorts:
            params['sorts'] = ','.join(self.sorts)
        i = 0
        num_found = None
        seen_cursors = {params['cursor']} if params.get('cursor') else set()
        while True:
            r = self.session.post(
                self.scrape_url,
                params=params,
                auth=self.auth,
                **self.request_kwargs,
            )
            j = r.json()
            if j.get('error'):
                yield j
            self._handle_scrape_error(j)
            r.raise_for_status()
            if num_found is None:
                num_found = self._parse_total(j.get('total'))
            if self._num_found is None:
                self._num_found = num_found

            cursor = j.get('cursor')
            if cursor:
                if cursor in seen_cursors:
                    raise ValueError('Scrape pagination cursor did not advance (cycle)')
                seen_cursors.add(cursor)
            params['cursor'] = cursor
            for item in j['items']:
                i += 1
                yield item
            if not j.get('cursor'):
                if i != num_found:
                    raise ReadTimeout(
                        'The server failed to return results in the'
                        f' allotted amount of time for {r.request.url}'
                    )
                break

    @staticmethod
    def _fts_response_json(r):
        """Parse a full-text search API response, raising on API errors.

        The FTS API reports errors in three shapes, all seen in November 2026:

        - ``{"user_message": {"msg_type": "ERROR", "text": "..."}}``, with a
          4xx status for invalid parameters;
        - ``{"user_message": {"msg_type": "Invalid or expired scroll id"}}``,
          with a 200 status and no ``text`` key;
        - ``{"error": "UPSTREAM_ERROR", "message": "..."}``, with a 5xx status.

        Any ``user_message`` is treated as an error, even alongside hits: no
        advisory (non-error) ``user_message`` has been observed, and raising is
        safer than silently returning partial results.

        :param r: The :class:`requests.Response` from the FTS API.
        :returns: The decoded JSON body.
        :raises ValueError: If the body is not JSON, the status is not 2xx, or
            the body carries a ``user_message``. The message includes the
            server's text when there is one, otherwise the HTTP status.
        """
        try:
            j = r.json()
        except ValueError:
            raise ValueError(
                f'full-text search failed: {r.status_code} {r.reason}'
            ) from None

        user_message = j.get('user_message') if isinstance(j, dict) else None
        if r.ok and not user_message:
            return j

        text = None
        if isinstance(user_message, dict):
            text = user_message.get('text') or user_message.get('msg_type')
        elif user_message:
            text = str(user_message)
        elif isinstance(j, dict):
            text = j.get('message') or j.get('error')
        if not text:
            text = f'{r.status_code} {r.reason}'
        raise ValueError(f'full-text search failed: {text}')

    def _full_text_search(self):
        """Yield hits from the full-text search API, following the scroll.

        Pages are requested with ``scroll`` set to the JSON boolean ``true``
        and the previous page's ``_scroll_id`` until a page has no hits. If a
        ``size`` param is given, a single page of that size is requested with
        ``scroll`` set to ``false``.

        :returns: A generator of hit dicts.
        :raises ValueError: If the API reports an error on any page.
        """
        d = {
            'q': self.query,
            'size': '10000',
            'from': '0',
            'scroll': True,
        }

        if 'scope' in self.params:
            d['scope'] = self.params['scope']

        if 'size' in self.params:
            d['scroll'] = False
            d['size'] = self.params['size']

        while True:
            r = self.session.post(
                self.fts_url, json=d, auth=self.auth, **self.request_kwargs
            )
            j = self._fts_response_json(r)
            scroll_id = j.get('_scroll_id')
            hits = j.get('hits', {}).get('hits')
            if not hits:
                return
            yield from hits
            if d['scroll'] is False:
                break
            if not scroll_id:
                raise ValueError('Full-text search returned hits without a scroll ID')
            d['scroll_id'] = scroll_id

    def _make_results_generator(self):
        if self.fts:
            return self._full_text_search()
        if 'user_aggs' in self.params:
            return self._user_aggs()
        elif 'page' in self.params:
            return self._advanced_search()
        else:
            return self._scrape()

    def _user_aggs(self):
        """Experimental support for user aggregations."""
        params = self.params.copy()
        params.pop('count', None)
        params.update(page='1', rows='1', output='json')
        r = self.session.get(
            self.search_url, params=params, auth=self.auth, **self.request_kwargs
        )
        j = r.json()
        if j.get('error'):
            yield j
        for agg in j.get('response', {}).get('aggregations', {}).items():
            yield {agg[0]: agg[1]}

    @property
    def num_found(self):
        if self._num_found is None:
            if not self.fts and 'page' in self.params:
                p = self.params.copy()
                p['output'] = 'json'
                r = self.session.get(
                    self.search_url, params=p, auth=self.auth, **self.request_kwargs
                )
                r.raise_for_status()
                j = r.json()
                if j.get('error'):
                    raise ValueError(j['error'])
                self._num_found = self._parse_total(
                    j.get('response', {}).get('numFound')
                )
            elif not self.fts:
                p = self.params.copy()
                p['total_only'] = 'true'
                r = self.session.post(
                    self.scrape_url, params=p, auth=self.auth, **self.request_kwargs
                )
                j = r.json()
                self._handle_scrape_error(j)
                r.raise_for_status()
                self._num_found = self._parse_total(j.get('total'))
            else:
                p = self.params.copy()
                p['q'] = self.query
                r = self.session.get(
                    self.fts_url,
                    params=p,
                    auth=self.auth,
                    **self.request_kwargs,
                )
                j = self._fts_response_json(r)
                self._num_found = self._parse_total(j.get('hits', {}).get('total'))
        return self._num_found

    @staticmethod
    def _parse_total(total):
        if isinstance(total, dict):
            total = total.get('value')
        if isinstance(total, bool) or not isinstance(total, (int, str)):
            raise ValueError('Search response has no valid total')
        total = int(total)
        if total < 0:
            raise ValueError('Search response has a negative total')
        return total

    def _handle_scrape_error(self, j):
        if 'error' in j:
            if all(s in j['error'].lower() for s in ['invalid', 'secret']):
                if not j['error'].endswith('.'):
                    j['error'] += '.'
                raise ValueError(
                    f"{j['error']} Try running 'ia configure' and retrying."
                )
            raise ValueError(j.get('error'))

    def _get_item_from_search_result(self, search_result):
        return self.session.get_item(search_result['identifier'])

    def iter_as_results(self):
        """Iterate over search results as raw result dicts.

        :returns: A :class:`SearchIterator` yielding result dicts.
        :raises ValueError: While iterating, if the search API reports an
            error. For full-text search this can happen partway through, for
            example when the scroll id expires between pages.

        Usage::

            >>> search = session.search_items('collection:nasa')
            >>> for result in search.iter_as_results():
            ...     print(result['identifier'])
        """
        return SearchIterator(self, self._make_results_generator())

    def iter_as_items(self):
        """Iterate over search results as :class:`Item` objects.

        Each result is automatically fetched as a full Item object,
        which may result in additional API calls.

        :returns: A :class:`SearchIterator` yielding :class:`Item` objects.
        :raises ValueError: While iterating, if the search API reports an
            error. For full-text search this can happen partway through, for
            example when the scroll id expires between pages.

        Usage::

            >>> search = session.search_items('collection:nasa')
            >>> for item in search.iter_as_items():
            ...     print(item.metadata.get('title'))
        """
        _map = map(self._get_item_from_search_result, self._make_results_generator())
        return SearchIterator(self, _map)

    def __len__(self):
        return self.num_found


class SearchIterator:
    """This class is an iterator wrapper for search results.

    It provides access to the underlying Search, and supports
    len() (since that is known initially)."""

    def __init__(self, search, iterator):
        self.search = search
        self.iterator = iterator

    def __len__(self):
        return self.search.num_found

    def __next__(self):
        return next(self.iterator)

    def __iter__(self):
        return self

    def __repr__(self):
        return f'{self.__class__.__name__}({self.search!r}, {self.iterator!r})'
