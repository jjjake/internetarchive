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
internetarchive.files
~~~~~~~~~~~~~~~~~~~~~

:copyright: (C) 2012-2024 by Internet Archive.
:license: AGPL 3, see LICENSE for more details.
"""

import logging
import os
import shutil
import stat
import socket
import sys
import tempfile
from contextlib import nullcontext, suppress
from email.utils import parsedate_to_datetime
from pathlib import Path
from time import sleep
from urllib.parse import quote

from requests.exceptions import (
    ConnectionError,
    ConnectTimeout,
    HTTPError,
    ReadTimeout,
    RetryError,
)
from tqdm import tqdm

from internetarchive import auth, exceptions, iarequest, utils

log = logging.getLogger(__name__)


class BaseFile:
    """Base class for Archive.org file objects.

    This class provides common attributes for file objects. It extracts
    file metadata from item metadata and provides access to file properties
    like size, format, checksums, and modification time.

    Attributes:
        identifier: The item identifier this file belongs to.
        name: The filename.
        size: File size in bytes.
        source: File source (``'original'``, ``'derivative'``, ``'metadata'``).
        format: File format (e.g., ``'JPEG'``, ``'Ogg Vorbis'``).
        md5: MD5 checksum of the file.
        sha1: SHA1 checksum of the file.
        mtime: Modification time as a Unix timestamp.
        crc32: CRC32 checksum of the file.
        exists: ``True`` if the file exists in the item's metadata.
    """

    def __init__(self, item_metadata, name, file_metadata=None):
        if file_metadata is None:
            file_metadata = {}
        name = name.strip('/')
        if not file_metadata:
            for f in item_metadata.get('files', []):
                if f.get('name') == name:
                    file_metadata = f
                    break

        self.identifier = item_metadata.get('metadata', {}).get('identifier')
        self.name = name
        self.size = None
        self.source = None
        self.format = None
        self.md5 = None
        self.sha1 = None
        self.mtime = None
        self.crc32 = None

        self.exists = bool(file_metadata)

        for key in file_metadata:
            setattr(self, key, file_metadata[key])
        # An additional, more orderly way to access file metadata,
        # which avoids filtering the attributes.
        self.metadata = file_metadata
        self.mtime = float(self.mtime) if self.mtime else 0
        self.size = int(self.size) if self.size else 0


class File(BaseFile):
    """This class represents a file in an archive.org item. You
    can use this class to access the file metadata::

        >>> import internetarchive
        >>> item = internetarchive.Item('stairs')
        >>> file = internetarchive.File(item, 'stairs.avi')
        >>> print(f.format, f.size)
        ('Cinepack', '3786730')

    Or to download a file::

        >>> file.download()
        >>> file.download('fabulous_movie_of_stairs.avi')

    This class also uses IA's S3-like interface to delete a file
    from an item. You need to supply your IAS3 credentials in
    environment variables in order to delete::

        >>> file.delete(access_key='Y6oUrAcCEs4sK8ey',
        ...             secret_key='youRSECRETKEYzZzZ')

    You can retrieve S3 keys here: `https://archive.org/account/s3.php
    <https://archive.org/account/s3.php>`__

    """

    def __init__(self, item, name, file_metadata=None):
        """
        :param item: The item that the file is part of.
        :param name: The filename of the file.
        :param file_metadata: A dict of metadata for the given file.
        """
        super().__init__(item.item_metadata, name, file_metadata)
        self.item = item
        url_parts = {
            'protocol': item.session.protocol,
            'id': self.identifier,
            'name': quote(name.encode('utf-8')),
            'host': item.session.host,
        }
        self.url = '{protocol}//{host}/download/{id}/{name}'.format(**url_parts)
        if self.item.session.access_key and self.item.session.secret_key:
            self.auth = auth.S3Auth(
                self.item.session.access_key, self.item.session.secret_key
            )
        else:
            self.auth = None

    def __repr__(self):
        return (
            f'File(identifier={self.identifier!r}, '
            f'filename={self.name!r}, '
            f'size={self.size!r}, '
            f'format={self.format!r})'
        )

    def download(  # noqa: C901,PLR0911,PLR0912,PLR0915
        self,
        file_path=None,
        verbose=None,
        ignore_existing=None,
        checksum=None,
        checksum_archive=None,
        destdir=None,
        retries=None,
        ignore_errors=None,
        fileobj=None,
        return_responses=None,
        no_change_timestamp=None,
        params=None,
        chunk_size=None,
        stdout=None,
        ors=None,
        timeout=None,
        headers=None,
        count_views=False,
    ):
        """Download the file into the current working directory.

        :param file_path: Download file to the given file_path.
        :param verbose: Turn on verbose output.
        :param ignore_existing: Overwrite local files if they already exist.
        :param checksum: Skip downloading file based on checksum.
        :param checksum_archive: Skip downloading file based on checksum, and
                                 skip checksum validation if it already succeeded
                                 (will create and use _checksum_archive.txt).
        :param destdir: The directory to download files to.
        :param retries: The number of times to retry on failed requests.
        :param ignore_errors: Don't fail if a single file fails to
                              download, continue to download other files.
        :param fileobj: Write data to the given file-like object
                        (e.g. sys.stdout).
        :param return_responses: Rather than downloading files to disk, return
                                 a list of response objects.
        :param no_change_timestamp: If True, leave the time stamp as the
                                    current time instead of changing it to
                                    that given in the original archive.
        :param stdout: Print contents of file to stdout instead of
                       downloading to file.
        :param ors: Append a newline or $ORS to the end of file.
                    This is mainly intended to be used internally with `stdout`.
        :param params: URL parameters to send with download request.
                       By default the library injects ``cnt=0`` so downloads do
                       not count toward archive.org view counts; pass
                       ``count_views=True`` to omit it. An explicit ``cnt`` key
                       in ``params`` always wins.
        :param count_views: If True, omit the default ``cnt=0`` parameter so
                            the download counts toward archive.org view counts.
                            Has no effect if ``params`` already contains a
                            ``cnt`` key.
        :param headers: Extra HTTP headers to send with the download request.
                        Supplying a ``Range`` header (e.g.
                        ``{'Range': 'bytes=0-1023'}``) performs an intentional
                        partial fetch: the automatic resume behaviour and
                        full-file checksum validation are skipped, so the bytes
                        returned by the server are written as-is.

        :returns: ``True`` if file was successfully downloaded.
        """
        verbose = False if verbose is None else verbose
        ignore_existing = False if ignore_existing is None else ignore_existing
        checksum = False if checksum is None else checksum
        checksum_archive = False if checksum_archive is None else checksum_archive
        retries = retries or 2
        ignore_errors = ignore_errors or False
        return_responses = return_responses or False
        no_change_timestamp = no_change_timestamp or False
        params = dict(params) if params else {}
        if not count_views:
            params.setdefault('cnt', '0')
        timeout = 12 if not timeout else timeout
        headers = headers or {}
        original_headers = dict(headers)
        retries_sleep = 3  # TODO: exponential sleep
        external_fileobj = fileobj is not None
        writes_to_path = not (external_fileobj or stdout or return_responses)
        transfer_started = False
        # Whether the caller supplied an explicit Range header (case-insensitive).
        # An explicit range is an intentional partial fetch and must never trigger
        # auto-resume or full-file checksum validation.
        explicit_range = any(k.lower() == 'range' for k in headers)

        self.item.session.mount_http_adapter(max_retries=retries)
        file_path = file_path or self.name

        if os.name == 'nt' and not return_responses:
            file_path, _ = utils.sanitize_windows_relpath(
                file_path,
                verbose=bool(verbose),
                printer=lambda m: print(m, file=sys.stderr),
            )

        if destdir:
            if writes_to_path:
                try:
                    os.makedirs(destdir, exist_ok=True)
                except OSError:
                    pass
                if os.path.isfile(destdir):
                    raise OSError(f'{destdir} is not a directory!')
            file_path = os.path.join(destdir, file_path)

        # Windows sanitization handled earlier; legacy comment removed.

        # Directory traversal guard (all platforms). Ensure target path is inside destdir
        # (or cwd if none provided). Determine intended base directory.
        intended_base = destdir if destdir else os.getcwd()
        try:
            if not utils.is_path_within_directory(
                intended_base, os.path.abspath(file_path)
            ):
                raise exceptions.DirectoryTraversalError(
                    f'Unsafe file path resolved outside destination directory: {file_path}'
                )
        except AttributeError:
            # Fallback if DirectoryTraversalError not present (older versions); re-raise generic.
            raise OSError(
                f'Unsafe file path resolved outside destination directory: {file_path}'
            )

        parent_dir = os.path.dirname(file_path)

        # Warn (not fail) if path length may cause Windows issues (>240 chars typical safe limit)
        if os.name == 'nt' and len(os.path.abspath(file_path)) > 240:
            log.warning('Long path may cause issues: %s', file_path)
            if verbose:
                print(
                    f' warning: long path may cause issues: {file_path}',
                    file=sys.stderr,
                )

        # Check if we should skip... (never when streaming to stdout: the
        # local filesystem is irrelevant to a stdout download).
        if (
            writes_to_path
            and not explicit_range
            and os.path.exists(file_path.encode('utf-8'))
        ):
            if checksum_archive:
                checksum_archive_filename = '_checksum_archive.txt'
                if not os.path.exists(checksum_archive_filename):
                    with open(checksum_archive_filename, 'w', encoding='utf-8') as f:
                        pass
                with open(checksum_archive_filename, encoding='utf-8') as f:
                    checksum_archive_data = f.read().splitlines()
                if file_path in checksum_archive_data:
                    msg = (
                        f'skipping {file_path}, '
                        f'file already exists based on checksum_archive.'
                    )
                    log.info(msg)
                    if verbose:
                        print(f' {msg}', file=sys.stderr)
                    return
            if ignore_existing:
                msg = f'skipping {file_path}, file already exists.'
                log.info(msg)
                if verbose:
                    print(f' {msg}', file=sys.stderr)
                return
            elif checksum or checksum_archive:
                with open(file_path, 'rb') as fp:
                    md5_sum = utils.get_md5(fp)

                if md5_sum == self.md5:
                    msg = (
                        f'skipping {file_path}, file already exists based on checksum.'
                    )
                    log.info(msg)
                    if verbose:
                        print(f' {msg}', file=sys.stderr)
                    if checksum_archive:
                        # add file to checksum_archive to skip it next time
                        with open(
                            checksum_archive_filename, 'a', encoding='utf-8'
                        ) as f:
                            f.write(f'{file_path}\n')
                    return

        # Retry loop
        force_full_download = False
        verify_resumed = False
        while True:
            headers = original_headers.copy()
            resume = False
            response = None
            temporary_path = None
            try:
                if parent_dir != '' and writes_to_path:
                    os.makedirs(parent_dir, exist_ok=True)

                if (
                    writes_to_path
                    and not ignore_existing
                    and self.name != f'{self.identifier}_files.xml'
                    and os.path.exists(file_path.encode('utf-8'))
                ):
                    st = os.stat(file_path.encode('utf-8'))
                    # Only auto-resume when the caller has not supplied an explicit
                    # Range header (e.g. via the ``--range`` CLI flag). An explicit
                    # range is an intentional partial fetch and must not trigger the
                    # resume seek/append or the full-file checksum validation below.
                    # (Resume is also skipped for stdout, since seeking a pipe fails
                    # and there is no local partial file to append to.)
                    if (
                        0 < st.st_size < self.size
                        and not (checksum or checksum_archive)
                        and not explicit_range
                        and self.md5
                        and not force_full_download
                    ):
                        # Recompute the resume Range from the current file size on
                        # every attempt so it stays aligned with the seek offset
                        # below; a stale Range left over from a prior attempt would
                        # re-fetch already-written bytes and corrupt the file.
                        # Preserve any caller-supplied headers; only set Range.
                        headers = {**headers, "Range": f"bytes={st.st_size}-"}
                        resume = True

                response = self.item.session.get(
                    self.url,
                    stream=True,
                    timeout=timeout,
                    auth=self.auth,
                    params=params,
                    headers=headers,
                )
                # Get timestamp from Last-Modified header
                last_mod_header = response.headers.get('Last-Modified')
                if last_mod_header:
                    dt = parsedate_to_datetime(last_mod_header)
                    last_mod_mtime = dt.timestamp()
                else:
                    last_mod_mtime = self.mtime

                response.raise_for_status()

                if resume:
                    if response.status_code == 200:
                        # The server ignored Range; replace, rather than append.
                        resume = False
                    else:
                        content_range = response.headers.get('Content-Range', '')
                        unit, _, value = content_range.partition(' ')
                        interval, _, total = value.partition('/')
                        start, _, end = interval.partition('-')
                        if (
                            response.status_code != 206
                            or unit != 'bytes'
                            or response.headers.get('Content-Encoding', 'identity').lower() != 'identity'
                            or start != str(st.st_size)
                            or not end.isdecimal()
                            or not total.isdecimal()
                            or int(end) != int(total) - 1
                            or int(total) != self.size
                            or int(end) < st.st_size
                        ):
                            force_full_download = True
                            raise OSError(
                                f'Invalid resume Content-Range: {content_range!r}'
                            )
                        verify_resumed = True

                # Check if we should skip based on last modified time...
                if (
                    writes_to_path
                    and not explicit_range
                    and not (checksum or checksum_archive)
                    and not verify_resumed
                    and not transfer_started
                    and not force_full_download
                    and os.path.exists(file_path.encode('utf-8'))
                ):
                    st = os.stat(file_path.encode('utf-8'))
                    if st.st_mtime == last_mod_mtime:
                        if self.name == f'{self.identifier}_files.xml' or (
                            st.st_size == self.size
                        ):
                            msg = (
                                f'skipping {file_path}, file already exists based on '
                                'length and date.'
                            )
                            log.info(msg)
                            if verbose:
                                print(f' {msg}', file=sys.stderr)
                            return

                elif return_responses:
                    result = response
                    response = None  # Transfer ownership to the caller.
                    return result

                if verbose:
                    total = int(response.headers.get('content-length', 0)) or None
                    progress_bar = tqdm(
                        desc=f' downloading {self.name}',
                        total=total,
                        unit='iB',
                        unit_scale=True,
                        unit_divisor=1024,
                    )
                else:
                    progress_bar = nullcontext()

                if not chunk_size:
                    chunk_size = 1048576
                if stdout:
                    # stdout is its own sink; never fall back to a local file,
                    # even on a retry (which must keep writing to the pipe).
                    fileobj = os.fdopen(sys.stdout.fileno(), 'wb', closefd=False)
                elif writes_to_path:
                    if resume and not os.path.exists(file_path):
                        force_full_download = True
                        raise OSError('Local partial file disappeared before resume')
                    if os.path.exists(file_path):
                        # Preserve the original even when resuming a partial file.
                        # Do not replace the symlink itself; replace its checked target.
                        replacement_target = os.path.realpath(file_path)
                        if not utils.is_path_within_directory(
                            intended_base, replacement_target
                        ):
                            raise exceptions.DirectoryTraversalError(
                                f'Unsafe replacement path: {replacement_target}'
                            )
                        replacement_mode = stat.S_IMODE(
                            os.stat(replacement_target).st_mode
                        )
                        fileobj = tempfile.NamedTemporaryFile(
                            mode='wb', dir=os.path.dirname(replacement_target),
                            delete=False,
                        )
                        temporary_path = fileobj.name
                    else:
                        fileobj = open(file_path.encode('utf-8'), 'wb')

                # Once a caller-owned stream has been entered, do not retry
                # into a different destination or duplicate output on a pipe.
                transfer_started = True
                with fileobj, progress_bar as bar:
                    if resume:
                        with open(file_path, 'rb') as partial:
                            shutil.copyfileobj(partial, fileobj, length=chunk_size)
                        if fileobj.tell() != st.st_size:
                            force_full_download = True
                            raise OSError('Local partial file changed during resume')
                    for chunk in response.iter_content(chunk_size=chunk_size):
                        if chunk:
                            size = fileobj.write(chunk)
                            if bar is not None:
                                bar.update(size)
                    if ors:
                        fileobj.write(os.environ.get("ORS", "\n").encode("utf-8"))

                if verify_resumed:
                    with open(temporary_path or file_path, 'rb') as fh:
                        local_checksum = (
                            utils.get_md5(fh)
                            if os.fstat(fh.fileno()).st_size == self.size else None
                        )
                    if local_checksum != self.md5:
                        force_full_download = True
                        msg = (
                            f"\"{file_path}\" corrupt, "
                            "checksums do not match. "
                            "Remote file may have been modified, "
                            "retry download."
                        )
                        if temporary_path is None:
                            os.remove(file_path.encode('utf-8'))
                        raise exceptions.InvalidChecksumError(msg)
                if temporary_path is not None:
                    os.chmod(temporary_path, replacement_mode & 0o777)
                    os.replace(temporary_path, replacement_target)
                    temporary_path = None
                break
            except (
                RetryError,
                HTTPError,
                ConnectTimeout,
                OSError,
                ReadTimeout,
                exceptions.InvalidChecksumError,
            ) as exc:
                # An automatic resume can fail when the remote file changed.
                # Retry from zero; explicit Range requests still fail fast.
                resp = getattr(exc, 'response', None)
                unsatisfiable = getattr(resp, 'status_code', None) == 416
                if unsatisfiable and resume:
                    force_full_download = True
                    unsatisfiable = False
                if (
                    retries > 0 and not unsatisfiable
                    and (writes_to_path or not transfer_started)
                ):
                    if response is not None:
                        response.close()
                        response = None
                    retries -= 1
                    msg = (
                        'download failed, sleeping for '
                        f'{retries_sleep} seconds and retrying. '
                        f'{retries} retries left.'
                    )
                    log.warning(msg)
                    sleep(retries_sleep)
                    continue
                if unsatisfiable:
                    valid = resp.headers.get('Content-Range', '')
                    rng = headers.get('Range', '')
                    msg = (
                        f'error downloading {file_path}: requested range '
                        f'{rng!r} not satisfiable'
                        + (f' (file is {valid})' if valid else '')
                    )
                else:
                    msg = f'error downloading file {file_path}, exception raised: {exc}'
                log.error(msg)
                # A failed transfer does not establish local file corruption.
                if verbose:
                    print(f' {msg}', file=sys.stderr)
                if ignore_errors:
                    return False
                else:
                    raise exc
            finally:
                if temporary_path is not None:
                    with suppress(FileNotFoundError):
                        os.unlink(temporary_path)
                if response is not None:
                    response.close()

        # Set mtime only on a file written by this download.
        if writes_to_path and not no_change_timestamp:
            # If we want to set the timestamp to that of the original archive...
            with suppress(OSError):  # Probably file-like object, e.g. sys.stdout.
                os.utime(file_path.encode('utf-8'), (0, last_mod_mtime))

        msg = f'downloaded {self.identifier}/{self.name} to {file_path}'
        log.info(msg)
        return True

    def delete(
        self,
        cascade_delete=None,
        access_key=None,
        secret_key=None,
        verbose=None,
        debug=None,
        retries=None,
        headers=None,
    ):
        """Delete a file from the Archive.

        Note: Some files -- such as ``<itemname>_meta.xml`` -- cannot be deleted.

        :param cascade_delete: Delete all files associated with the specified
                               file, including upstream derivatives and the original.
        :param access_key: IA-S3 access_key to use when making the given request.
        :param secret_key: IA-S3 secret_key to use when making the given request.
        :param verbose: Print actions to stdout.
        :param debug: Set to True to print headers to stdout and exit
                      without sending the delete request.
        """
        cascade_delete = '0' if not cascade_delete else '1'
        access_key = self.item.session.access_key if not access_key else access_key
        secret_key = self.item.session.secret_key if not secret_key else secret_key
        debug = debug or False
        verbose = verbose or False
        max_retries = retries or 2
        headers = headers or {}

        if 'x-archive-cascade-delete' not in headers:
            headers['x-archive-cascade-delete'] = cascade_delete

        url = f'{self.item.session.protocol}//s3.us.archive.org/{self.identifier}/{quote(self.name)}'
        self.item.session.mount_http_adapter(
            max_retries=max_retries, status_forcelist=[503], host='s3.us.archive.org'
        )
        request = iarequest.S3Request(
            method='DELETE',
            url=url,
            headers=headers,
            access_key=access_key,
            secret_key=secret_key,
        )
        if debug:
            return request
        else:
            if verbose:
                msg = f' deleting: {self.name}'
                if cascade_delete == '1':
                    msg += ' and all derivative files.'
                print(msg, file=sys.stderr)
            prepared_request = self.item.session.prepare_request(request)

            try:
                resp = self.item.session.send(prepared_request)
                resp.raise_for_status()
            except (RetryError, HTTPError, ConnectTimeout, OSError, ReadTimeout) as exc:
                error_msg = f'Error deleting {url}, {exc}'
                log.error(error_msg)
                raise
            else:
                return resp
            finally:
                # The retry adapter is mounted to the session object.
                # Make sure to remove it after delete, so it isn't
                # mounted if and when the session object is used for an
                # upload. This is important because we use custom retry
                # handling for IA-S3 uploads.
                url_prefix = f'{self.item.session.protocol}//s3.us.archive.org'
                del self.item.session.adapters[url_prefix]


class OnTheFlyFile(File):
    """A file that is generated on-the-fly by Archive.org (e.g., EPUB, MOBI)."""

    def __init__(self, item, name):
        """
        :param item: The item that the file is part of.
        :param name: The filename of the file.
        """
        super().__init__(item.item_metadata, name)
