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
internetarchive.item
~~~~~~~~~~~~~~~~~~~~

:copyright: (C) 2012-2024 by Internet Archive.
:license: AGPL 3, see LICENSE for more details.
"""

from __future__ import annotations

import io
import math
import os
import socket
import sys
from collections.abc import Mapping, MutableMapping
from contextlib import suppress
from copy import deepcopy
from datetime import datetime
from fnmatch import fnmatch
from functools import total_ordering
from logging import getLogger
from time import sleep
from typing import Optional
from urllib.parse import quote, urlparse
from xml.parsers.expat import ExpatError

from requests import Request, Response
from requests.exceptions import HTTPError
from tqdm import tqdm

from internetarchive import catalog, exceptions
from internetarchive.auth import S3Auth
from internetarchive.files import File
from internetarchive.iarequest import MetadataRequest, S3Request
from internetarchive.utils import (
    IdentifierListAsItems,
    IterableToFileAdapter,
    chunk_generator,
    flatten_pipe_patterns,
    get_file_size,
    get_md5,
    get_s3_xml_text,
    is_dir,
    iter_directory,
    json,
    norm_filepath,
    validate_s3_identifier,
)

log = getLogger(__name__)

#: Metadata API extended-error codes meaning the identifier is not taken:
#: 103 (unbacked user item, never created) and 104 (deleted).
NOT_EXISTS_ERRCODES = frozenset({103, 104})

# Attributes never removed when a reload drops a response key of the same name.
_PROTECTED_ATTRS = frozenset(
    {'identifier', 'session', 'urls', 'item_metadata', 'exists', 'errcode', 'error'}
)


def _parse_errcode(value) -> int | None:
    """Return a Metadata API ``errcode`` as an int, or ``None``.

    :param value: The ``errcode`` value from the response, if any.

    :returns: The code as an int, or ``None`` if absent or not an integer.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@total_ordering
class BaseItem:
    """Base class for Archive.org items.

    This class provides common functionality for both :class:`Item` and
    :class:`Collection` classes. It handles loading and storing item
    metadata from the Archive.org Metadata API.

    .. note::
        This class should not be instantiated directly. Use :class:`Item`
        or :class:`Collection` instead.
    """

    EXCLUDED_ITEM_METADATA_KEYS = ('workable_servers', 'server')

    def __init__(
        self,
        identifier: str | None = None,
        item_metadata: Mapping | None = None,
    ):
        # Default attributes.
        self.identifier = identifier
        self.item_metadata = item_metadata or {}
        #: ``True`` if the identifier is taken. See :meth:`load` for the rule.
        self.exists = False
        #: Integer ``errcode`` from a Metadata API extended error, else ``None``.
        self.errcode: int | None = None
        #: ``error`` text from a Metadata API extended error, else ``None``.
        self.error: str | None = None

        self._reset_response_attrs()

        # Load item.
        self.load()

    def _reset_response_attrs(self) -> None:
        """Set the attributes filled from a Metadata API response to defaults."""
        self.metadata: dict = {}
        self.files: list[dict] = []
        self.created = None
        self.d1 = None
        self.d2 = None
        self.dir = None
        self.files_count = None
        self.item_size = None
        self.reviews: list = []
        self.server = None
        self.uniq = None
        self.updated = None
        self.tasks = None
        self.is_dark = None

    def __repr__(self) -> str:
        name = self.__class__.__name__
        if self.error is not None or self.errcode is not None:
            return (
                f'{name}(identifier={self.identifier!r}, '
                f'errcode={self.errcode!r}, error={self.error!r})'
            )
        notloaded = ', item_metadata={}' if not self.exists else ''
        return f'{name}(identifier={self.identifier!r}{notloaded})'

    def load(self, item_metadata: Mapping | None = None) -> None:
        """Load or reload item metadata.

        Populates the item's attributes from the metadata dict. This is
        called automatically during initialization and can be called
        again to refresh the item's state.

        Sets :attr:`exists`, :attr:`errcode` and :attr:`error` from the
        Metadata API response, which is requested with ``extended_err=1``
        (see :meth:`ArchiveSession.get_metadata
        <internetarchive.session.ArchiveSession.get_metadata>`):

        - ``{}`` (never created): ``exists`` is ``False``.
        - ``errcode`` 103 (unbacked user item, never created) or 104
          (deleted): ``exists`` is ``False``.
        - Any other non-empty response, including one with no ``metadata``
          key, ``errcode`` 101 (creation pending), 102 (data nodes
          offline), 105, 106, 400, or an ``error`` with no ``errcode``:
          ``exists`` is ``True``. The identifier is taken, but the item may
          not be readable right now; check :attr:`error`.

        :param item_metadata: Optional new metadata dict to load.
                             If not provided, uses the existing metadata.
                             When given (including ``{}``), it replaces the
                             previous response: attributes set from keys of
                             the old response are reset or removed first.
        """
        if item_metadata is not None:
            for key in self.item_metadata:
                if key not in _PROTECTED_ATTRS:
                    with suppress(AttributeError):
                        delattr(self, key)
            self._reset_response_attrs()
            self.item_metadata = item_metadata

        for key in self.item_metadata:
            setattr(self, key, self.item_metadata[key])

        error = self.item_metadata.get('error')
        self.error = None if error is None else str(error)
        self.errcode = _parse_errcode(self.item_metadata.get('errcode'))
        self.exists = (
            bool(self.item_metadata) and self.errcode not in NOT_EXISTS_ERRCODES
        )

        if not self.identifier:
            self.identifier = self.metadata.get('identifier')

        mc = self.metadata.get('collection', [])
        # TODO: The `type: ignore` on the following line should be removed.  See #518
        self.collection = IdentifierListAsItems(mc, self.session)  # type: ignore

    def __eq__(self, other) -> bool:
        return self.item_metadata == other.item_metadata or (
            self.item_metadata.keys() == other.item_metadata.keys()
            and all(
                self.item_metadata[x] == other.item_metadata[x]
                for x in self.item_metadata
                if x not in self.EXCLUDED_ITEM_METADATA_KEYS
            )
        )

    def __le__(self, other) -> bool:
        return self.identifier <= other.identifier

    def __hash__(self) -> int:
        without_excluded_keys = {
            k: v
            for k, v in self.item_metadata.items()
            if k not in self.EXCLUDED_ITEM_METADATA_KEYS
        }
        return hash(
            json.dumps(without_excluded_keys, sort_keys=True, check_circular=False)  # type: ignore
        )


class Item(BaseItem):
    """This class represents an archive.org item. Generally this class
    should not be used directly, but rather via the
    ``internetarchive.get_item()`` function::

        >>> from internetarchive import get_item
        >>> item = get_item('stairs')
        >>> print(item.metadata)

    Or to modify the metadata for an item::

        >>> metadata = {'title': 'The Stairs'}
        >>> item.modify_metadata(metadata)
        >>> print(item.metadata['title'])
        'The Stairs'

    This class also uses IA's S3-like interface to upload files to an
    item. You need to supply your IAS3 credentials in environment
    variables in order to upload::

        >>> item.upload('myfile.tar', access_key='Y6oUrAcCEs4sK8ey',
        ...                           secret_key='youRSECRETKEYzZzZ')
        True

    You can retrieve S3 keys here: `https://archive.org/account/s3.php
    <https://archive.org/account/s3.php>`__

    Use ``item.exists`` to check whether the identifier is taken. Metadata
    is requested with ``extended_err=1``, so an item that exists or existed
    but cannot be served sets ``item.error`` (text) and usually
    ``item.errcode`` (int); both are ``None`` for a normal item:

        >>> item = get_item('some-deleted-item')
        >>> item.exists, item.errcode, item.error
        (False, 104, '...')

    ``exists`` is ``False`` for ``{}`` (never created) and for ``errcode``
    103 (unbacked user item, never created) or 104 (deleted). It is
    ``True`` for every other response, including 101 (creation pending)
    and 102 (data nodes offline), where the identifier is taken but the
    item cannot be read right now. See
    `Extended errors <https://archive.org/developers/md-read.html>`__.
    """

    def __init__(
        self,
        archive_session,
        identifier: str,
        item_metadata: Mapping | None = None,
    ):
        """
        :param archive_session: :class:`ArchiveSession <ArchiveSession>`

        :param identifier: The globally unique Archive.org identifier for this item.

                           An identifier is composed of any unique combination of
                           alphanumeric characters, underscore ( _ ) and dash ( - ). While
                           there are no official limits it is strongly suggested that they
                           be between 5 and 80 characters in length. Identifiers must be
                           unique across the entirety of Internet Archive, not simply
                           unique within a single collection.

                           Once defined an identifier can not be changed. It will travel
                           with the item or object and is involved in every manner of
                           accessing or referring to the item.

        :param item_metadata: The Archive.org item metadata used to initialize
                              this item.  If no item metadata is provided, it will be
                              retrieved from Archive.org using the provided identifier.
        """
        self.session = archive_session
        super().__init__(identifier, item_metadata)

        self.urls = Item.URLs(self)

        if self.metadata.get('title'):
            # A copyable link to the item, in MediaWiki format
            details = self.urls.details  # type: ignore
            self.wikilink = (
                f'* [{details} {self.identifier}] -- {self.metadata["title"]}'
            )

    class URLs:
        def __init__(self, itm_obj):
            self._itm_obj = itm_obj
            self._paths = []
            self._make_URL('details')
            self._make_URL('metadata')
            self._make_URL('download')
            self._make_URL('history')
            self._make_URL('edit')
            self._make_URL('editxml')
            self._make_URL('manage')
            if self._itm_obj.metadata.get('mediatype') == 'collection':
                self._make_tab_URL('about')
                self._make_tab_URL('collection')

        def _make_tab_URL(self, tab: str) -> None:
            """Make URLs for the separate tabs of Collections details page."""
            self._make_URL(tab, self.details + f'&tab={tab}')  # type: ignore

        DEFAULT_URL_FORMAT = (
            '{0.session.protocol}//{0.session.host}/{path}/{0.identifier}'
        )

        def _make_URL(self, path: str, url_format: str = DEFAULT_URL_FORMAT) -> None:
            setattr(self, path, url_format.format(self._itm_obj, path=path))
            self._paths.append(path)

        def __str__(self) -> str:
            return f'URLs ({", ".join(self._paths)}) for {self._itm_obj.identifier}'

    def refresh(self, item_metadata: Mapping | None = None, **kwargs) -> None:
        """Refresh the item's metadata from Archive.org.

        Fetches the latest metadata from the Archive.org Metadata API and
        reloads the item's attributes.

        :param item_metadata: Optional metadata dict to use instead of
                             fetching from Archive.org.
        :param kwargs: Additional keyword arguments passed to
                      :meth:`ArchiveSession.get_metadata`.
        """
        if not item_metadata:
            item_metadata = self.session.get_metadata(self.identifier, **kwargs)
        self.load(item_metadata)

    def identifier_available(self) -> bool:
        """Check if the item identifier is available for creating a
        new item.

        :return: `True` if identifier is available, or `False` if it is
                 not available.
        """
        url = f'{self.session.protocol}//{self.session.host}/services/check_identifier.php'
        params = {'output': 'json', 'identifier': self.identifier}
        response = self.session.get(url, params=params)
        availability = response.json()['code']
        return availability == 'available'

    def get_task_summary(
        self,
        params: Mapping | None = None,
        request_kwargs: Mapping | None = None,
    ) -> dict:
        """Get a summary of the item's pending tasks.

        :param params: Params to send with your request.

        :returns: A summary of the item's pending tasks.
        """
        return self.session.get_tasks_summary(self.identifier, params, request_kwargs)

    def no_tasks_pending(
        self,
        params: Mapping | None = None,
        request_kwargs: Mapping | None = None,
    ) -> bool:
        """Check if there is any pending task for the item.

        :param params: Params to send with your request.

        :returns: `True` if no tasks are pending, otherwise `False`.
        """
        return all(
            x == 0 for x in self.get_task_summary(params, request_kwargs).values()
        )

    def get_all_item_tasks(
        self,
        params: dict | None = None,
        request_kwargs: Mapping | None = None,
    ) -> list[catalog.CatalogTask]:
        """Get a list of all tasks for the item, pending and complete.

        :param params: Query parameters, refer to
                       `Tasks API
                       <https://archive.org/services/docs/api/tasks.html>`_
                       for available parameters.

        :param request_kwargs: Keyword arguments that
                               :py:func:`requests.get` takes.

        :returns: A list of all tasks for the item, pending and complete.
        """
        params = params or {}
        params.update({'catalog': 1, 'history': 1})
        return self.session.get_tasks(self.identifier, params, request_kwargs)

    def get_history(
        self,
        params: Mapping | None = None,
        request_kwargs: Mapping | None = None,
    ) -> list[catalog.CatalogTask]:
        """Get a list of completed catalog tasks for the item.

        :param params: Params to send with your request.

        :returns: A list of completed catalog tasks for the item.
        """
        return list(self.session.iter_history(self.identifier, params, request_kwargs))

    def get_catalog(
        self,
        params: Mapping | None = None,
        request_kwargs: Mapping | None = None,
    ) -> list[catalog.CatalogTask]:
        """Get a list of pending catalog tasks for the item.

        :param params: Params to send with your request.

        :returns: A list of pending catalog tasks for the item.
        """
        return list(self.session.iter_catalog(self.identifier, params, request_kwargs))

    def derive(
        self,
        priority: int = 0,
        remove_derived: str | None = None,
        reduced_priority: bool = False,
        data: MutableMapping | None = None,
        headers: Mapping | None = None,
        request_kwargs: Mapping | None = None,
    ) -> Response:
        """Derive an item.

        :param priority: Task priority from 10 to -10 [default: 0]

        :param remove_derived: You can use wildcards ("globs")
                               to only remove *some* prior derivatives.
                               For example, "*" (typed without the
                               quotation marks) specifies that all
                               derivatives (in the item's top directory)
                               are to be rebuilt. "*.mp4" specifies that
                               all "*.mp4" deriviatives are to be rebuilt.
                               "{*.gif,*thumbs/*.jpg}" specifies that all
                               GIF and thumbs are to be rebuilt.

        :param reduced_priority: Submit your derive at a lower priority.
                                 This option is helpful to get around rate-limiting.
                                 Your task will more likely be accepted, but it might
                                 not run for a long time. Note that you still may be
                                 subject to rate-limiting.

        :returns: :class:`requests.Response`
        """
        data = data or {}

        if remove_derived is not None:
            if not data.get('args'):
                data['args'] = {'remove_derived': remove_derived}
            else:
                data['args'].update({'remove_derived': remove_derived})

        r = self.session.submit_task(
            self.identifier,
            'derive.php',
            priority=priority,
            data=data,
            headers=headers,
            reduced_priority=reduced_priority,
            request_kwargs=request_kwargs,
        )
        r.raise_for_status()
        return r

    def fixer(
        self,
        ops: list | str | None = None,
        priority: int | str | None = None,
        reduced_priority: bool = False,
        data: MutableMapping | None = None,
        headers: Mapping | None = None,
        request_kwargs: Mapping | None = None,
    ) -> Response:
        """Submit a fixer task on an item.

        :param ops: The fixer operation(s) to run on the item
                    [default: noop].

        :param priority: The task priority.

        :param reduced_priority: Submit your derive at a lower priority.
                                 This option is helpful to get around rate-limiting.
                                 Your task will more likely be accepted, but it might
                                 not run for a long time. Note that you still may be
                                 subject to rate-limiting. This is different than
                                 ``priority`` in that it will allow you to possibly
                                 avoid rate-limiting.

        :param data: Additional parameters to submit with
                     the task.

        :returns: :class:`requests.Response`
        """
        data = data or {}

        ops = ops or ['noop']
        if not isinstance(ops, (list, tuple, set)):
            ops = [ops]
        data['args'] = data.get('args') or {}
        for op in ops:
            data['args'][op] = '1'

        r = self.session.submit_task(
            self.identifier,
            'fixer.php',
            priority=priority,
            data=data,
            headers=headers,
            reduced_priority=reduced_priority,
            request_kwargs=request_kwargs,
        )
        r.raise_for_status()
        return r

    def undark(
        self,
        comment: str,
        priority: int | str | None = None,
        reduced_priority: bool = False,
        data: Mapping | None = None,
        request_kwargs: Mapping | None = None,
    ) -> Response:
        """Undark the item.

        :param comment: The curation comment explaining reason for
                        undarking item

        :param priority: The task priority.

        :param reduced_priority: Submit your derive at a lower priority.
                                 This option is helpful to get around rate-limiting.
                                 Your task will more likely be accepted, but it might
                                 not run for a long time. Note that you still may be
                                 subject to rate-limiting. This is different than
                                 ``priority`` in that it will allow you to possibly
                                 avoid rate-limiting.

        :param data: Additional parameters to submit with
                     the task.

        :returns: :class:`requests.Response`
        """
        r = self.session.submit_task(
            self.identifier,
            'make_undark.php',
            comment=comment,
            priority=priority,
            data=data,
            reduced_priority=reduced_priority,
            request_kwargs=request_kwargs,
        )
        r.raise_for_status()
        return r

    # TODO: dark and undark have different order for data and reduced_pripoity
    def dark(
        self,
        comment: str,
        priority: int | str | None = None,
        data: Mapping | None = None,
        reduced_priority: bool = False,
        request_kwargs: Mapping | None = None,
    ) -> Response:
        """Dark the item.

        :param comment: The curation comment explaining reason for
                        darking item

        :param priority: The task priority.

        :param reduced_priority: Submit your derive at a lower priority.
                                 This option is helpful to get around rate-limiting.
                                 Your task will more likely be accepted, but it might
                                 not run for a long time. Note that you still may be
                                 subject to rate-limiting. This is different than
                                 ``priority`` in that it will allow you to possibly
                                 avoid rate-limiting.

        :param data: Additional parameters to submit with
                     the task.

        :returns: :class:`requests.Response`
        """
        r = self.session.submit_task(
            self.identifier,
            'make_dark.php',
            comment=comment,
            priority=priority,
            data=data,
            reduced_priority=reduced_priority,
            request_kwargs=request_kwargs,
        )
        r.raise_for_status()
        return r

    def get_review(self) -> Response:
        """Get review written by the current user for this item.
        Use `Item.reviews` or `Item.item_metadata['reviews']` to get all reviews for this item.

        :returns: :class:`requests.Response` containing review data as JSON.
        :raises HTTPError: If the request fails.
        """
        u = f'{self.session.protocol}//{self.session.host}/services/reviews.php'
        p = {'identifier': self.identifier}
        a = S3Auth(self.session.access_key, self.session.secret_key)
        r = self.session.get(u, params=p, auth=a)
        r.raise_for_status()
        return r

    def index_review(self, username=None, screenname=None, itemname=None) -> Response:
        """Mark a review as indexable (visible in search results).

        Specify exactly one of ``username``, ``screenname``, or ``itemname``
        to identify which review to index.

        :param username: The username of the reviewer.
        :param screenname: The screen name of the reviewer.
        :param itemname: The item name associated with the review.

        :returns: :class:`requests.Response`
        :raises HTTPError: If the request fails.
        """
        u = f'{self.session.protocol}//{self.session.host}/services/reviews.php'
        p = {'identifier': self.identifier}
        d = {'noindex': '0'}
        if username:
            d['username'] = username
        elif screenname:
            d['screenname'] = screenname
        elif itemname:
            d['itemname'] = itemname
        a = S3Auth(self.session.access_key, self.session.secret_key)
        r = self.session.put(u, params=p, data=d, auth=a)
        r.raise_for_status()
        return r

    def noindex_review(self, username=None, screenname=None, itemname=None) -> Response:
        """Mark a review as non-indexable (hidden from search results).

        Specify exactly one of ``username``, ``screenname``, or ``itemname``
        to identify which review to hide.

        :param username: The username of the reviewer.
        :param screenname: The screen name of the reviewer.
        :param itemname: The item name associated with the review.

        :returns: :class:`requests.Response`
        :raises HTTPError: If the request fails.
        """
        u = f'{self.session.protocol}//{self.session.host}/services/reviews.php'
        p = {'identifier': self.identifier}
        d = {'noindex': '1'}
        if username:
            d['username'] = username
        elif screenname:
            d['screenname'] = screenname
        elif itemname:
            d['itemname'] = itemname
        a = S3Auth(self.session.access_key, self.session.secret_key)
        r = self.session.put(u, params=p, data=d, auth=a)
        r.raise_for_status()
        return r

    def delete_review(self, username=None, screenname=None, itemname=None) -> Response:
        """Delete a review from this item.

        Specify exactly one of ``username``, ``screenname``, or ``itemname``
        to identify which review to delete.

        :param username: The username of the reviewer.
        :param screenname: The screen name of the reviewer.
        :param itemname: The item name associated with the review.

        :returns: :class:`requests.Response`
        :raises HTTPError: If the request fails.
        """
        u = f'{self.session.protocol}//{self.session.host}/services/reviews.php'
        p = {'identifier': self.identifier}
        d = None
        if username:
            d = {'username': username}
        elif screenname:
            d = {'screenname': screenname}
        elif itemname:
            d = {'itemname': itemname}
        a = S3Auth(self.session.access_key, self.session.secret_key)
        r = self.session.delete(u, params=p, data=d, auth=a)
        r.raise_for_status()
        return r

    def review(self, title, body, stars=None) -> Response:
        """Submit a review for this item.

        :param title: The title of the review.
        :param body: The body text of the review.
        :param stars: Optional star rating (typically 1-5).

        :returns: :class:`requests.Response`
        :raises HTTPError: If the request fails.
        """
        u = f'{self.session.protocol}//{self.session.host}/services/reviews.php'
        p = {'identifier': self.identifier}
        d = {'title': title, 'body': body}
        if stars:
            d['stars'] = stars
        a = S3Auth(self.session.access_key, self.session.secret_key)
        r = self.session.post(u, params=p, json=d, auth=a)
        r.raise_for_status()
        return r

    def get_file(self, file_name: str, file_metadata: Mapping | None = None) -> File:
        """Get a :class:`File <File>` object for the named file.

        :param file_metadata: a dict of metadata for the
                              given file.

        :returns: An :class:`internetarchive.File <File>` object.
        """
        return File(self, file_name, file_metadata)

    def get_files(
        self,
        files: File | list[File] | None = None,
        formats: str | list[str] | None = None,
        glob_pattern: str | list[str] | None = None,
        exclude_pattern: str | list[str] | None = None,
        on_the_fly: bool = False,
    ):
        """Get files from the item, optionally filtered by various criteria.

        :param files: Only return files matching these filenames.
        :param formats: Only return files matching these formats
                       (e.g., ``'JPEG'``, ``'Ogg Vorbis'``).
        :param glob_pattern: Only return files matching this glob pattern
                            (e.g., ``'*.mp4'``). Multiple patterns can be
                            separated by ``|``, passed as a list, or a
                            mix of both (e.g., ``['*.mp4|*.xml', '*.jpg']``).
        :param exclude_pattern: Exclude files matching this glob pattern.
                               Multiple patterns can be separated by ``|``,
                               passed as a list, or a mix of both.
        :param on_the_fly: Include on-the-fly derivative files (EPUB, MOBI,
                          DAISY, MARCXML) that are generated on request.

        :yields: :class:`File` objects matching the specified criteria.

        Usage::

            >>> item = get_item('nasa')
            >>> for f in item.get_files(formats='JPEG'):
            ...     print(f.name)
        """
        files = files or []
        formats = formats or []
        exclude_pattern = exclude_pattern or ''
        on_the_fly = bool(on_the_fly)

        if not isinstance(files, (list, tuple, set)):
            files = [files]
        if not isinstance(formats, (list, tuple, set)):
            formats = [formats]

        item_files = deepcopy(self.files)
        # Add support for on-the-fly files (e.g. EPUB).
        if on_the_fly:
            otf_files = [
                ('EPUB', f'{self.identifier}.epub'),
                ('MOBI', f'{self.identifier}.mobi'),
                ('DAISY', f'{self.identifier}_daisy.zip'),
                ('MARCXML', f'{self.identifier}_archive_marc.xml'),
            ]
            for format, file_name in otf_files:
                item_files.append({'name': file_name, 'format': format, 'otf': True})

        if not any(k for k in [files, formats, glob_pattern]):
            for f in item_files:
                yield self.get_file(str(f.get('name')), file_metadata=f)

        for f in item_files:
            if f.get('name') in files:
                yield self.get_file(str(f.get('name')))
            elif f.get('format') in formats:
                yield self.get_file(str(f.get('name')))
            elif glob_pattern:
                patterns = flatten_pipe_patterns(glob_pattern)
                exclude_patterns = flatten_pipe_patterns(exclude_pattern)
                for p in patterns:
                    if fnmatch(f.get('name', ''), p):
                        if not any(
                            fnmatch(f.get('name', ''), e) for e in exclude_patterns
                        ):
                            yield self.get_file(str(f.get('name')))

    def _download_range_jobs(
        self,
        range_jobs: list[tuple[str, str]],
        headers: Mapping | None = None,
        **kwargs,
    ) -> list[Request | Response]:
        """Stream partial (byte-range) downloads for an ordered list of jobs.

        Each job is a ``(filename, range_header_value)`` tuple. Jobs are written
        in order with **no** separator between them (``ors=False``), so the bytes
        returned by the server are concatenated raw -- concatenated gzip members
        (e.g. ``.warc.gz`` records) stay byte-adjacent and can be piped to
        ``zcat``. The same file may appear more than once.

        :param range_jobs: Ordered ``(filename, "bytes=...")`` tuples.
        :param headers: Extra HTTP headers merged into each request (the per-job
                        ``Range`` header takes precedence).
        :param kwargs: Download options forwarded to :meth:`File.download`.
        :returns: A list of responses if ``return_responses`` is set, else a list
                  of the filenames whose download failed (empty if all succeeded),
                  mirroring :meth:`download`.
        """
        base_headers = dict(headers) if headers else {}
        return_responses = kwargs.get("return_responses")
        responses = []
        errors = []
        for name, byte_range in range_jobs:
            f = self.get_file(name)
            if kwargs.get("dry_run"):
                print(f.url)
                continue
            r = f.download(
                f.name,
                verbose=kwargs.get("verbose"),
                ignore_existing=kwargs.get("ignore_existing"),
                checksum=kwargs.get("checksum"),
                checksum_archive=kwargs.get("checksum_archive"),
                destdir=kwargs.get("destdir"),
                retries=kwargs.get("retries"),
                ignore_errors=kwargs.get("ignore_errors"),
                fileobj=kwargs.get("fileobj"),
                return_responses=return_responses,
                no_change_timestamp=kwargs.get("no_change_timestamp"),
                params=kwargs.get("params"),
                stdout=kwargs.get("stdout"),
                ors=False,  # raw concatenation, no separator between segments
                timeout=kwargs.get("timeout"),
                headers={**base_headers, "Range": byte_range},
                count_views=kwargs.get("count_views", False),
            )
            if return_responses:
                responses.append(r)
            if r is False:
                errors.append(f.name)
        return responses if return_responses else errors

    # ruff: noqa: PLR0912, PLR0913, PLR0917
    def download(
        self,
        files: File | list[File] | None = None,
        formats: str | list[str] | None = None,
        glob_pattern: str | list[str] | None = None,
        exclude_pattern: str | list[str] | None = None,
        dry_run: bool = False,
        verbose: bool = False,
        ignore_existing: bool = False,
        checksum: bool = False,
        checksum_archive: bool = False,
        destdir: str | None = None,
        no_directory: bool = False,
        retries: int | None = None,
        item_index: int | None = None,
        ignore_errors: bool = False,
        on_the_fly: bool = False,
        return_responses: bool = False,
        no_change_timestamp: bool = False,
        ignore_history_dir: bool = False,
        source: str | list[str] | None = None,
        exclude_source: str | list[str] | None = None,
        stdout: bool = False,
        params: Mapping | None = None,
        timeout: float | tuple[int, float] | None = None,
        count_views: bool = False,
        headers: Mapping | None = None,
        range_jobs: list[tuple[str, str]] | None = None,
    ) -> list[Request | Response]:
        """Download files from an item.

        :param files: Only download files matching given file names.

        :param formats: Only download files matching the given
                        Formats.

        :param glob_pattern: Only download files matching the given
                             glob pattern. Multiple patterns can be
                             separated by ``|``, passed as a list, or a
                             mix of both.

        :param exclude_pattern: Exclude files matching the given glob pattern.
                                Multiple patterns can be separated by ``|``,
                                passed as a list, or a mix of both.

        :param dry_run: Output download URLs to stdout, don't
                        download anything.

        :param verbose: Turn on verbose output.

        :param ignore_existing: Skip files that already exist
                                locally.

        :param checksum: Skip downloading file based on checksum.

        :param checksum_archive: Skip downloading file based on checksum, and skip
                                 checksum validation if it already succeeded
                                 (will create and use _checksum_archive.txt).

        :param destdir: The directory to download files to.

        :param no_directory: Download files to current working
                             directory rather than creating an item directory.

        :param retries: The number of times to retry on failed
                        requests.

        :param item_index: The index of the item for displaying
                           progress in bulk downloads.

        :param ignore_errors: Don't fail if a single file fails to
                              download, continue to download other files.

        :param on_the_fly: Download on-the-fly files (i.e. derivative EPUB,
                           MOBI, DAISY files).

        :param return_responses: Rather than downloading files to disk, return
                                 a list of response objects.

        :param no_change_timestamp: If True, leave the time stamp as the
                                    current time instead of changing it to that given in
                                    the original archive.

        :param source: Filter files based on their source value in files.xml
                       (i.e. `original`, `derivative`, `metadata`).

        :param exclude_source: Filter files based on their source value in files.xml
                               (i.e. `original`, `derivative`, `metadata`).

        :param params: URL parameters to send with the download request.
                       By default the library injects ``cnt=0`` so downloads do
                       not count toward archive.org view counts; pass
                       ``count_views=True`` to omit it. An explicit ``cnt`` key
                       in ``params`` always wins.

        :param count_views: If True, omit the default ``cnt=0`` parameter so
                            downloads count toward archive.org view counts.

        :param headers: Extra HTTP headers to send with each download request.
                        Supplying a ``Range`` header (e.g.
                        ``{'Range': 'bytes=0-1023'}``) performs an intentional
                        partial fetch, skipping resume and full-file checksum
                        validation.

        :param range_jobs: An ordered list of ``(filename, range_header_value)``
                           tuples for partial (byte-range) downloads, e.g.
                           ``[('a.warc.gz', 'bytes=0-1023')]``. Intended for use
                           with ``stdout=True``: each job is streamed in order
                           with **no** separator between them (raw
                           concatenation), so the same file may appear more than
                           once. When set, this supersedes ``files``/``formats``/
                           ``glob_pattern`` selection.

        :param ignore_history_dir: Do not download any files from the history
                                   dir. This param defaults to ``False``.

        :returns: True if if all files have been downloaded successfully.
        """
        dry_run = bool(dry_run)
        verbose = bool(verbose)
        ignore_existing = bool(ignore_existing)
        ignore_errors = bool(ignore_errors)
        checksum = bool(checksum)
        checksum_archive = bool(checksum_archive)
        no_directory = bool(no_directory)
        return_responses = bool(return_responses)
        no_change_timestamp = bool(no_change_timestamp)
        ignore_history_dir = bool(ignore_history_dir)
        params = params or None
        if source:
            if not isinstance(source, list):
                source = [source]
        if exclude_source:
            if not isinstance(exclude_source, list):
                exclude_source = [exclude_source]
        if stdout:
            fileobj = os.fdopen(sys.stdout.fileno(), "wb", closefd=False)
            verbose = False
        else:
            fileobj = None

        if not dry_run:
            if item_index and verbose:
                print(f'{self.identifier} ({item_index}):', file=sys.stderr)
            elif item_index is None and verbose:
                print(f'{self.identifier}:', file=sys.stderr)

        if self.is_dark:
            msg = f'skipping {self.identifier}, item is dark'
            log.warning(msg)
            if verbose:
                print(f' {msg}', file=sys.stderr)
            return []
        elif self.metadata == {}:
            msg = f'skipping {self.identifier}, item does not exist.'
            log.warning(msg)
            if verbose:
                print(f' {msg}', file=sys.stderr)
            return []

        if range_jobs:
            return self._download_range_jobs(
                range_jobs,
                headers=headers,
                verbose=verbose,
                ignore_existing=ignore_existing,
                checksum=checksum,
                checksum_archive=checksum_archive,
                destdir=destdir,
                retries=retries,
                ignore_errors=ignore_errors,
                fileobj=fileobj,
                return_responses=return_responses,
                no_change_timestamp=no_change_timestamp,
                params=params,
                stdout=stdout,
                timeout=timeout,
                count_views=count_views,
                dry_run=dry_run,
            )

        if files:
            files = self.get_files(files, on_the_fly=on_the_fly)
        else:
            files = self.get_files(on_the_fly=on_the_fly)
        if formats:
            files = self.get_files(formats=formats, on_the_fly=on_the_fly)
        if glob_pattern:
            files = self.get_files(
                glob_pattern=glob_pattern,
                exclude_pattern=exclude_pattern,
                on_the_fly=on_the_fly,
            )
        if stdout:
            files = list(files)  # type: ignore

        errors = []
        downloaded = 0
        responses = []
        file_count = 0

        for f in files:  # type: ignore
            if ignore_history_dir is True:
                if f.name.startswith('history/'):
                    continue
            if source and not any(f.source == x for x in source):
                continue
            if exclude_source and any(f.source == x for x in exclude_source):
                continue
            file_count += 1
            if no_directory:
                path = f.name
            else:
                # Use forward slash as logical separator even on Windows so that
                # downstream sanitization treats backslashes inside remote filenames as data.
                if os.name == 'nt':
                    path = f'{self.identifier}/{f.name}'
                else:
                    path = os.path.join(str(self.identifier), f.name)
            if dry_run:
                print(f.url)
                continue
            if stdout and file_count < len(files):  # type: ignore
                ors = True
            else:
                ors = False
            try:
                r = f.download(
                    path,
                    verbose,
                    ignore_existing,
                    checksum,
                    checksum_archive,
                    destdir,
                    retries,
                    ignore_errors,
                    fileobj,
                    return_responses,
                    no_change_timestamp,
                    params,
                    None,
                    stdout,
                    ors,
                    timeout,
                    headers=headers,
                    count_views=count_views,
                )
            except exceptions.DirectoryTraversalError as exc:  # type: ignore
                # Record error and continue; do not abort entire download batch.
                msg = f'error: {exc}'
                log.error(msg)
                # Always surface to stderr so user sees the skip.
                print(f' {msg}', file=sys.stderr)
                errors.append(f.name)
                continue
            if return_responses:
                responses.append(r)

            if r is False:
                errors.append(f.name)
            else:
                downloaded += 1

        if file_count == 0:
            msg = f'skipping {self.identifier}, no matching files found.'
            log.info(msg)
            if verbose:
                print(f' {msg}', file=sys.stderr)
            return []

        return responses if return_responses else errors

    def modify_metadata(
        self,
        metadata: Mapping,
        target: str | None = None,
        append: bool = False,
        expect: Mapping | None = None,
        append_list: bool = False,
        insert: bool = False,
        priority: int = 0,
        access_key: str | None = None,
        secret_key: str | None = None,
        debug: bool = False,
        headers: Mapping | None = None,
        reduced_priority: bool = False,
        request_kwargs: Mapping | None = None,
        timeout: float | None = None,
        refresh: bool = True,
    ) -> Request | Response:
        """Modify the metadata of an existing item on Archive.org.

        Note: The Metadata Write API does not yet comply with the
        latest Json-Patch standard. It currently complies with `version 02
        <https://tools.ietf.org/html/draft-ietf-appsawg-json-patch-02>`__.

        :param metadata: Metadata used to update the item.

        :param target: Set the metadata target to update.

        :param priority: Set task priority.

        :param append: Append value to an existing multi-value
                       metadata field.

        :param expect: Provide a dict of expectations to be tested
                       server-side before applying patch to item metadata.

        :param append_list: Append values to an existing multi-value
                            metadata field. No duplicate values will be added.

        :param refresh: Refresh the item metadata after the request.

        :param reduced_priority: Submit your task at a lower priority.
                                 This option is helpful to get around rate-limiting.
                                 Your task will more likely be accepted, but it might
                                 not run for a long time. Note that you still may be
                                 subject to rate-limiting.

        :returns: A Request if debug else a Response.

        Usage::

            >>> import internetarchive
            >>> item = internetarchive.Item('mapi_test_item1')
            >>> md = {'new_key': 'new_value', 'foo': ['bar', 'bar2']}
            >>> item.modify_metadata(md)
        """
        append = bool(append)
        access_key = access_key or self.session.access_key
        secret_key = secret_key or self.session.secret_key
        debug = bool(debug)
        headers = headers or {}
        expect = expect or {}
        request_kwargs = request_kwargs or {}
        if timeout:
            request_kwargs["timeout"] = float(timeout)  # type: ignore
        else:
            request_kwargs["timeout"] = 60  # type: ignore

        _headers = self.session.headers.copy()
        _headers.update(headers)

        url = f'{self.session.protocol}//{self.session.host}/metadata/{self.identifier}'
        # TODO: currently files and metadata targets do not support dict's,
        # but they might someday?? refactor this check.
        source_metadata = self.item_metadata
        request = MetadataRequest(
            method='POST',
            url=url,
            metadata=metadata,
            headers=_headers,
            source_metadata=source_metadata,
            target=target,
            priority=priority,
            access_key=access_key,
            secret_key=secret_key,
            append=append,
            expect=expect,
            append_list=append_list,
            insert=insert,
            reduced_priority=reduced_priority,
        )
        # Must use Session.prepare_request to make sure session settings
        # are used on request!
        prepared_request = request.prepare()
        if debug:
            return prepared_request
        resp = self.session.send(prepared_request, **request_kwargs)
        # Re-initialize the Item object with the updated metadata.
        if refresh:
            self.refresh()
        return resp

    def delete_flag(
        self,
        category: str,
        user: str | None = None,
    ) -> Response:
        """Delete a flag from this item.

        :param category: The flag category to delete.
        :param user: The user who set the flag. Defaults to the current
                    user's screenname prefixed with ``@``.

        :returns: :class:`requests.Response`
        """
        if user is None:
            user = f"@{self.session.config.get('general', {}).get('screenname')}"
        url = f'{self.session.protocol}//{self.session.host}/services/flags/admin.php'
        headers = {'Accept': 'text/json'}  # must be text/json specifically
        params = {'identifier': self.identifier, 'category': category, 'user': user}
        r = self.session.delete(url, headers=headers, params=params)
        return r

    def add_flag(
        self,
        category: str,
        user: str | None = None,
    ) -> Response:
        """Add a flag to this item.

        :param category: The flag category to add.
        :param user: The user adding the flag. Defaults to the current
                    user's screenname prefixed with ``@``.

        :returns: :class:`requests.Response`
        """
        if user is None:
            user = f"@{self.session.config.get('general', {}).get('screenname')}"
        url = f'{self.session.protocol}//{self.session.host}/services/flags/admin.php'
        headers = {'Accept': 'text/json'}  # must be text/json specifically
        params = {'identifier': self.identifier, 'category': category, 'user': user}
        r = self.session.put(url, headers=headers, params=params)
        return r

    def get_flags(self) -> Response:
        """Get all flags for this item.

        :returns: :class:`requests.Response` containing flag data as JSON.
        """
        url = f'{self.session.protocol}//{self.session.host}/services/flags/admin.php'
        headers = {'Accept': 'text/json'}  # must be text/json specifically
        params = {'identifier': self.identifier}
        r = self.session.get(url, headers=headers, params=params)
        return r

    # TODO: `list` parameter name shadows the Python builtin
    def remove_from_simplelist(self, parent, list) -> Response:
        """Remove item from a simplelist.

        :returns: :class:`requests.Response`
        """
        patch = {
            'op': 'delete',
            'parent': parent,
            'list': list,
        }
        data = {
            '-patch': json.dumps(patch),
            '-target': 'simplelists',
        }
        r = self.session.post(self.urls.metadata, data=data)  # type: ignore
        return r

    def upload_file(  # noqa: PLR0915, C901 TODO: Refactor this method to reduce complexity
        self,
        body,
        key: str | None = None,
        metadata: Mapping | None = None,
        file_metadata: Mapping | None = None,
        headers: dict | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        queue_derive: bool = False,
        verbose: bool = False,
        verify: bool = False,
        checksum: bool = False,
        delete: bool = False,
        retries: int | None = None,
        retries_sleep: int | None = None,
        debug: bool = False,
        validate_identifier: bool = False,
        request_kwargs: MutableMapping | None = None,
        _remote_files: Mapping | None = None,
    ) -> Request | Response:
        """Upload a single file to an item. The item will be created
        if it does not exist.

        :param body: File or data to be uploaded (filepath or file-like object).

        :param key: Remote filename.

        :param metadata: Metadata used to create a new item.

        :param file_metadata: File-level metadata to add to
                              the files.xml entry for the file being
                              uploaded.

        :param headers: Add additional IA-S3 headers to request.

        :param queue_derive: Set to False to prevent an item from
                             being derived after upload.

        :param verify: Verify local MD5 checksum matches the MD5
                       checksum of the file received by IAS3.

        :param checksum: Skip based on checksum.

        :param delete: Delete local file after the upload has been
                       successfully verified.

        :param retries: Number of times to retry the given request
                        if S3 returns a 503 SlowDown error.

        :param retries_sleep: Amount of time to sleep between
                              ``retries``, in seconds.

        :param verbose: Print progress to stdout.

        :param debug: Set to True to print headers to stdout, and
                      exit without sending the upload request.

        :param validate_identifier: Set to True to validate the identifier before
                                    uploading the file.

        Usage::

            >>> import internetarchive
            >>> item = internetarchive.Item('identifier')
            >>> item.upload_file('/path/to/image.jpg',
            ...                  key='photos/image1.jpg')
            True
        """
        # Set defaults.
        headers = headers or {}
        metadata = metadata or {}
        file_metadata = file_metadata or {}
        access_key = access_key or self.session.access_key
        secret_key = secret_key or self.session.secret_key
        queue_derive = bool(queue_derive)
        verbose = bool(verbose)
        verify = bool(verify)
        delete = bool(delete)
        # Set checksum after delete.
        checksum = delete or checksum
        retries = retries or 0
        retries_sleep = retries_sleep or 30
        debug = bool(debug)
        validate_identifier = bool(validate_identifier)
        request_kwargs = dict(request_kwargs or {})
        if 'timeout' not in request_kwargs:
            request_kwargs['timeout'] = 120
        md5_sum = None

        _headers = self.session.headers.copy()
        _headers.update(headers)

        if not hasattr(body, 'read'):
            filename = body
            body = open(body, 'rb')
        else:
            if delete:
                raise ValueError('delete=True requires a local file path')
            filename = key or body.name

        def _source_identity(info):
            return (
                info.st_dev,
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )

        def _delete_verified_source():
            body.close()
            try:
                current = os.stat(filename, follow_symlinks=False)
            except FileNotFoundError:
                return
            if _source_identity(current) != original_identity:
                log.warning('Not deleting changed upload source: %s', filename)
                return
            os.remove(filename)

        try:
            original_identity = (
                _source_identity(os.fstat(body.fileno())) if delete else None
            )
            size = get_file_size(body)

            # Support for uploading empty files.
            if size == 0:
                _headers['Content-Length'] = '0'

            if not _headers.get('x-archive-size-hint'):
                _headers['x-archive-size-hint'] = str(size)

            # Build IA-S3 URL.
            if validate_identifier:
                validate_s3_identifier(self.identifier or "")
            if key is None:
                key = norm_filepath(os.fsdecode(os.fspath(filename))).split('/')[-1]
            key = norm_filepath(key).lstrip('/')
            base_url = f'{self.session.protocol}//s3.us.archive.org/{self.identifier}'
            url = f'{base_url}/{quote(key.encode("utf-8"))}'

            # Skip based on checksum only when a comparison is possible.
            if checksum and not self.tasks and not debug:
                remote_md5 = (
                    self.get_file(key).md5
                    if _remote_files is None
                    else _remote_files.get(key, {}).get('md5')
                )
                if remote_md5:
                    md5_sum = get_md5(body)
                if md5_sum is not None and remote_md5 == md5_sum:
                    log.info(f'{key} already exists: {url}')
                    if verbose:
                        print(f' {key} already exists, skipping.', file=sys.stderr)
                    if delete:
                        log.info(
                            f'{key} successfully uploaded to '
                            f'https://archive.org/download/{self.identifier}/{key} '
                            'and verified'
                        )
                        _delete_verified_source()
                        body = None
                    else:
                        body.close()
                    # Return an empty response object if checksums match.
                    return Response()

            # require the Content-MD5 header when delete is True.
            if verify or delete:
                if not md5_sum:
                    md5_sum = get_md5(body)
                _headers['Content-MD5'] = md5_sum
        except BaseException:
            if body is not None:
                body.close()
            raise

        def _build_request():
            body.seek(0, os.SEEK_SET)
            if verbose:
                try:
                    # hack to raise exception so we get some output for
                    # empty files.
                    if size == 0:
                        raise Exception

                    chunk_size = 1048576
                    expected_size = math.ceil(size / chunk_size)
                    chunks = chunk_generator(body, chunk_size)
                    progress_generator = tqdm(
                        chunks,
                        desc=f' uploading {key}',
                        dynamic_ncols=True,
                        total=expected_size,
                        unit='MiB',
                    )
                    data = None
                    # pre_encode is needed because http doesn't know that it
                    # needs to encode a TextIO object when it's wrapped
                    # in the Iterator from tqdm.
                    # So, this FileAdapter provides pre-encoded output
                    data = IterableToFileAdapter(
                        progress_generator,
                        size,
                        pre_encode=isinstance(body, io.TextIOBase),
                    )
                except Exception:
                    print(f' uploading {key}', file=sys.stderr)
                    data = body
            else:
                data = body

            request = S3Request(
                method='PUT',
                url=url,
                headers=_headers,
                data=data,
                metadata=metadata,
                file_metadata=file_metadata,
                access_key=access_key,
                secret_key=secret_key,
                queue_derive=queue_derive,
            )
            return request

        if debug:
            try:
                return self.session.prepare_request(_build_request())
            finally:
                body.close()
        else:
            response = None
            try:
                first_try = True
                while True:
                    error_msg = (
                        's3 is overloaded, sleeping for '
                        f'{retries_sleep} seconds and retrying. '
                        f'{retries} retries left.'
                    )
                    if retries > 0 and not first_try:
                        try:
                            overloaded = self.session.s3_is_overloaded(
                                access_key=access_key
                            )
                        except Exception as e:
                            error_msg = (
                                'error checking if s3 is overloaded via '
                                's3.us.archive.org?check_limit=1, '
                                f'exception raised: "{e}". '
                                f'sleeping for {retries_sleep} seconds and '
                                f'retrying. {retries} retries left.'
                            )
                            overloaded = True
                        if overloaded:
                            sleep(retries_sleep)
                            log.info(error_msg)
                            if verbose:
                                print(f' warning: {error_msg}', file=sys.stderr)
                            retries -= 1
                            continue
                    request = _build_request()
                    prepared_request = request.prepare()

                    # chunked transfer-encoding is NOT supported by IA-S3.
                    # It should NEVER be set. Requests adds it in certain
                    # scenarios (e.g. if content-length is 0). Stop it.
                    if prepared_request.headers.get('transfer-encoding') == 'chunked':
                        del prepared_request.headers['transfer-encoding']

                    response = self.session.send(
                        prepared_request, stream=True, **request_kwargs
                    )
                    if (response.status_code == 503) and (retries > 0):
                        if b'appears to be spam' in response.content:
                            log.info('detected as spam, upload failed')
                            break
                        response.close()
                        response = None
                        log.info(error_msg)
                        if verbose:
                            print(f' warning: {error_msg}', file=sys.stderr)
                        sleep(retries_sleep)
                        retries -= 1
                        first_try = False
                        continue
                    else:
                        if response.status_code == 503:
                            log.info('maximum retries exceeded, upload failed.')
                        break
                response.raise_for_status()
                log.info(f'uploaded {key} to {url}')
                if delete and response.status_code == 200:
                    log.info(
                        f'{key} successfully uploaded to '
                        f'https://archive.org/download/{self.identifier}/{key} '
                        'and verified'
                    )
                    _delete_verified_source()
                    body = None
                response.close()
                result = response
                response = None
                return result
            except ConnectionResetError as exc:
                # Get connection info from thread-local storage
                conn_info = self.session.get_connection_info()

                # Extract connection details
                src_ip_port = conn_info.get('src', 'unknown')
                dst_ip_port = conn_info.get('dst', 'unknown')
                src_ip = conn_info.get('src_ip', 'unknown')
                src_port = conn_info.get('src_port', 'unknown')
                dst_ip = conn_info.get('dst_ip', 'unknown')
                dst_port = conn_info.get('dst_port', 'unknown')

                # Get other diagnostic info
                ip = "unknown"
                http_path = "unknown"
                connection_header_value = "unknown"
                pool_status = "unknown"

                try:
                    # Parse URL for hostname and path
                    parsed_url = urlparse(prepared_request.url)
                    http_path = parsed_url.path

                    # Use resolved destination IP if available
                    if dst_ip and dst_ip != 'unknown':
                        ip = dst_ip
                    elif parsed_url.hostname:
                        hostname = parsed_url.hostname
                        ip = socket.gethostbyname(hostname)

                    # Check what Connection header was actually sent
                    connection_header_value = prepared_request.headers.get(
                        'Connection', 'not-set'
                    )

                    # Check if urllib3 pooled the connection for this host
                    adapter = self.session.get_adapter(prepared_request.url)
                    if hasattr(adapter, 'poolmanager'):
                        pool_key = adapter.poolmanager._get_pool_key(  # noqa: SLF001
                            prepared_request.url, None
                        )
                        pool = adapter.poolmanager.pools.get(pool_key)
                        if pool:
                            pool_status = f"requests={pool.num_requests}"
                        else:
                            pool_status = "no-pool"
                    else:
                        pool_status = "no-poolmanager"
                except Exception:
                    log.debug(
                        'error gathering diagnostic info for connection reset error, '
                        'Raising original exception.'
                    )

                # Construct enhanced error message with clear diagnostic context
                error_msg = (
                    f'Connection reset by peer while uploading {key} to '
                    f'{self.identifier} (src: {src_ip_port}, dst: {dst_ip_port}, '
                    f'path: {http_path}, UTC: {datetime.utcnow().isoformat()}, '
                    f'Connection: {connection_header_value}, Pool: {pool_status})'
                )
                log.error(error_msg)
                if verbose:
                    print(f' error: {error_msg}', file=sys.stderr)

                # Re-raise with enhanced message while preserving original traceback
                raise ConnectionResetError(error_msg) from exc
            except HTTPError as exc:
                try:
                    msg = get_s3_xml_text(exc.response.content)  # type: ignore
                except (
                    ExpatError
                ):  # probably HTTP 500 error and response is invalid XML
                    msg = (
                        'IA S3 returned invalid XML '  # type: ignore
                        f'(HTTP status code {exc.response.status_code}). '
                        'This is a server side error which is either temporary, '
                        'or requires the intervention of IA admins.'
                    )

                error_msg = f' error uploading {key} to {self.identifier}, {msg}'
                log.error(error_msg)
                if verbose:
                    print(f' error uploading {key}: {msg}', file=sys.stderr)
                # Raise HTTPError with error message.
                raise type(exc)(error_msg, response=exc.response, request=exc.request)
            finally:
                try:
                    if response is not None:
                        response.close()
                finally:
                    if body is not None:
                        body.close()

    def upload(
        self,
        files,
        metadata: Mapping | None = None,
        headers: dict | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        queue_derive=None,  # TODO: True if None??
        verbose: bool = False,
        verify: bool = False,
        checksum: bool = False,
        delete: bool = False,
        retries: int | None = None,
        retries_sleep: int | None = None,
        debug: bool = False,
        validate_identifier: bool = False,
        request_kwargs: dict | None = None,
    ) -> list[Request | Response]:
        r"""Upload files to an item. The item will be created if it
        does not exist.

        :param files: The filepaths or file-like objects to upload
                     (str, file, list, tuple, or dict).

        :param \*\*kwargs: Optional arguments that :func:`Item.upload_file()` takes.

        :returns: A list of :class:`requests.Response` objects.

        Usage::

            >>> import internetarchive
            >>> item = internetarchive.Item('identifier')
            >>> md = {'mediatype': 'image', 'creator': 'Jake Johnson'}
            >>> item.upload('/path/to/image.jpg', metadata=md, queue_derive=False)
            [<Response [200]>]

        Uploading multiple files::

            >>> r = item.upload(['file1.txt', 'file2.txt'])
            >>> r = item.upload([fileobj, fileobj2])
            >>> r = item.upload(('file1.txt', 'file2.txt'))

        Uploading file objects:

            >>> import io
            >>> f = io.BytesIO(b'some initial binary data: \x00\x01')
            >>> r = item.upload({'remote-name.txt': f})
            >>> f = io.BytesIO(b'some more binary data: \x00\x01')
            >>> f.name = 'remote-name.txt'
            >>> r = item.upload(f)

            *Note: file objects must either have a name attribute, or be uploaded in a
            dict where the key is the remote-name*

        Setting the remote filename with a dict::

            >>> r = item.upload({'remote-name.txt': '/path/to/local/file.txt'})
        """
        queue_derive = True if queue_derive is None else queue_derive
        if isinstance(files, dict):
            files = [files] if files.get('name') else list(files.items())
        if not isinstance(files, (list, tuple)):
            files = [files]

        entries = []
        for f in files:
            file_metadata = None
            remote_dir_name = None
            if isinstance(f, dict) and f.get('name'):
                file_metadata = f.copy()
                f = file_metadata.pop('name')
            if (isinstance(f, (str, os.PathLike)) and is_dir(f)) or (
                isinstance(f, tuple) and is_dir(f[-1])
            ):
                if isinstance(f, tuple):
                    remote_dir_name = norm_filepath(str(f[0])).strip('/')
                    f = f[-1]
                f = os.fsdecode(os.fspath(f))
                if remote_dir_name is None:
                    remote_dir_name = (
                        ''
                        if f.endswith(('/', os.sep))
                        else norm_filepath(f).rstrip('/')
                    )
                for filepath, key in iter_directory(f):
                    relative_key = norm_filepath(key).lstrip('/')
                    key = '/'.join(
                        part for part in (remote_dir_name, relative_key) if part
                    )
                    entries.append((filepath, key.lstrip('/'), file_metadata))
            else:
                if not isinstance(f, (list, tuple)):
                    key, body = None, f
                else:
                    key, body = f
                if key is not None:
                    key = norm_filepath(str(key)).lstrip('/')
                entries.append((body, key, file_metadata))

        headers = dict(headers or {})
        if entries and not headers.get('x-archive-size-hint'):
            # An upper bound is sufficient; do not hash files in this pass.
            sizes = [get_file_size(body) for body, _, _ in entries]
            if any(size is None for size in sizes):
                raise ValueError('Cannot determine upload batch size')
            headers['x-archive-size-hint'] = str(
                sum(size for size in sizes if size is not None)
            )

        remote_files: dict[str, dict] | None = None
        if len(entries) > 1 and (checksum or delete) and not self.tasks and not debug:
            remote_files = {}
            for remote_file in self.item_metadata.get('files', []):
                remote_files.setdefault(remote_file.get('name'), remote_file)

        responses = []
        uploaded = False
        for index, (body, key, file_metadata) in enumerate(entries, 1):
            lookup_kwargs = (
                {} if remote_files is None else {'_remote_files': remote_files}
            )
            resp = self.upload_file(
                body,
                key=key,
                metadata=metadata,
                file_metadata=file_metadata,
                headers=headers,
                access_key=access_key,
                secret_key=secret_key,
                queue_derive=queue_derive is True and index == len(entries),
                verbose=verbose,
                verify=verify,
                checksum=checksum,
                delete=delete,
                retries=retries,
                retries_sleep=retries_sleep,
                debug=debug,
                validate_identifier=validate_identifier,
                request_kwargs=request_kwargs,
                **lookup_kwargs,
            )
            responses.append(resp)
            if (
                not debug
                and isinstance(resp, Response)
                and resp.status_code is not None
            ):
                uploaded = True
                if remote_files is not None:
                    # Do not trust the initial metadata after overwriting a key.
                    remote_key = key
                    if remote_key is None:
                        source = body.name if hasattr(body, 'read') else body
                        remote_key = norm_filepath(
                            os.fsdecode(os.fspath(source))
                        ).split('/')[-1]
                    remote_files.pop(norm_filepath(remote_key).lstrip('/'), None)

        last_response = responses[-1] if responses else None
        if (
            queue_derive is True
            and uploaded
            and isinstance(last_response, Response)
            and last_response.status_code is None
        ):
            identifier = self.identifier
            if identifier is None:
                raise ValueError('Cannot derive an item without an identifier')
            tasks = catalog.Catalog(self.session, request_kwargs)
            tasks.auth = S3Auth(
                access_key or self.session.access_key,
                secret_key or self.session.secret_key,
            )
            tasks.submit_task(identifier, 'derive.php').raise_for_status()
        return responses


class Collection(Item):
    """This class represents an archive.org collection."""

    def __init__(self, *args, **kwargs):
        self.searches = {}
        if isinstance(args[0], Item):
            orig = args[0]
            args = (orig.session, orig.identifier, orig.item_metadata)
        super().__init__(*args, **kwargs)
        if self.metadata.get('mediatype', 'collection') != 'collection':
            raise ValueError('mediatype is not "collection"!')

        deflt_srh = f'collection:{self.identifier}'
        self._make_search('contents', self.metadata.get('search_collection', deflt_srh))
        self._make_search('subcollections', f'{deflt_srh} AND mediatype:collection')

    def _do_search(self, name: str, query: str):
        rtn = self.searches.setdefault(
            name, self.session.search_items(query, fields=['identifier'])
        )
        if not hasattr(self, f'{name}_count'):
            setattr(self, f'{name}_count', self.searches[name].num_found)
        return rtn.iter_as_items()

    def _make_search(self, name: str, query: str):
        setattr(self, name, lambda: self._do_search(name, query))
