"""Materiales efímeros K04. Sin alternativa basada en rutas temporales."""
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import stat
import sys

from app.services.backup_package import sha256_file

if sys.platform == "linux":
    import fcntl


class MaterialError(RuntimeError):
    pass


def require(condition):
    if not condition:
        raise MaterialError("RESTORE_MATERIAL_INVALID")


def _seals():
    return fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL


def _path(fd):
    return Path(f"/proc/self/fd/{fd}")


@dataclass(frozen=True, slots=True)
class Material:
    fd: int
    device: int
    inode: int
    size: int
    sha256: str

    @property
    def path(self):
        info = os.fstat(self.fd)
        require((info.st_dev, info.st_ino, info.st_size) == (self.device, self.inode, self.size))
        require(os.path.samestat(info, _path(self.fd).stat()))
        require(fcntl.fcntl(self.fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY)
        require(fcntl.fcntl(self.fd, fcntl.F_GET_SEALS) & _seals() == _seals())
        return _path(self.fd)


def seal(stack, stream, size, digest, *, executable=False):
    require(sys.platform == "linux" and size > 0)
    flags = os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING
    if executable:
        flags |= getattr(os, "MFD_EXEC", 0)
    writer = os.memfd_create("restore", flags)
    try:
        with os.fdopen(writer, "wb", closefd=False) as out:
            left = size
            while left:
                chunk = stream.read(min(left, 1024 * 1024))
                require(chunk)
                left -= out.write(chunk)
            require(not stream.read(1))
        return _finish(stack, writer, size, digest, executable)
    finally:
        os.close(writer)


def seal_rows(stack, rows):
    """Un memfd por COPY, incluso vacío. El productor limita filas y bytes."""
    writer = os.memfd_create("restore-copy", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        digest = sha256()
        size = count = 0
        with os.fdopen(writer, "wb", closefd=False) as out:
            for row in rows:
                size += out.write(row)
                digest.update(row)
                count += 1
        return count, _finish(stack, writer, size, digest.hexdigest(), False)
    finally:
        os.close(writer)


def _finish(stack, writer, size, digest, executable):
    os.fchmod(writer, 0o500 if executable else 0o400)
    fcntl.fcntl(writer, fcntl.F_ADD_SEALS, _seals())
    info = os.fstat(writer)
    reader = os.open(_path(writer), os.O_RDONLY | os.O_CLOEXEC)
    stack.callback(os.close, reader)
    material = Material(reader, info.st_dev, info.st_ino, size, digest)
    # La huella se comprueba después de impedir incluso escrituras por otro fd.
    require(sha256_file(material.path) == digest)
    return material


def _identity(info):
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns)


def from_file(stack, path, digest, *, size=None, executable=False):
    require(sys.platform == "linux" and path.anchor == "/" and ".." not in path.parts)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as source:
        parent = None
        for part in path.parent.parts:
            parent = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
            source.callback(os.close, parent)
        before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        expected = _identity(before)
        require(before.st_size == size if not executable else 0 < before.st_size <= 64 * 1024**2)
        fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=parent)
        source.callback(os.close, fd)
        require(_identity(os.fstat(fd)) == expected)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            material = seal(stack, stream, before.st_size, digest, executable=executable)
        require(_identity(os.fstat(fd)) == expected)
        require(_identity(os.stat(path.name, dir_fd=parent, follow_symlinks=False)) == expected)
        return material
