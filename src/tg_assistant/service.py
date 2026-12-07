"""Bounded shutdown and process-owned macOS power assertions; no child process."""
from contextlib import contextmanager
import ctypes
import hashlib
import os
from pathlib import Path
import signal
import sys
from threading import Event

from tg_assistant.storage import StorageError, _secure_path, file_lock


def control_path(database):
    safe = _secure_path(database, False)
    return safe.parent / ('control-' + hashlib.sha256(safe.name.encode()).hexdigest()[:16] + '.json')


def request_stop(database):
    import json
    path = control_path(database)
    # An unlocked service lease means the file could only be stale.
    active = False
    try:
        with file_lock(Path(str(database) + '.service.lock')):
            pass
    except StorageError:
        active = True
    if not active:
        raise StorageError('Локальный сервис не запущен.')
    try:
        nonce = json.loads(_secure_path(path, False).read_text())['nonce']
        request = Path(str(path) + '.stop')
        from tg_assistant.operations import new_file, publish
        temporary = Path(str(path) + '.request-' + os.urandom(8).hex())
        _, fd = new_file(temporary)
        try:
            with os.fdopen(fd, 'w') as output:
                output.write(nonce)
            try:
                publish(temporary, request)
            except FileExistsError:
                if _secure_path(request, False).read_text() != nonce:
                    raise StorageError('Устаревший запрос остановки; проверьте сервис.')
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, ValueError, KeyError, TypeError):
        raise StorageError('Сервис не принимает остановку; проверьте launchd.') from None
    return {'status': 'stop_requested', 'stopped': False}


@contextmanager
def lifecycle(database):
    import json
    import time
    from tg_assistant.operations import new_file
    path = control_path(database)
    request = Path(str(path) + '.stop')
    stopped = Event()
    with file_lock(Path(str(database) + '.service.lock')):
        for stale in (path, request):
            if stale.exists() or stale.is_symlink():
                _secure_path(stale, False)
                stale.unlink()
        nonce = os.urandom(32).hex()
        _, fd = new_file(path)
        with os.fdopen(fd, 'w') as output:
            json.dump({'nonce': nonce}, output)
        previous = {}
        def stop():
            if request.exists() or request.is_symlink():
                if _secure_path(request, False).read_text() == nonce:
                    stopped.set()
            return stopped.is_set()
        def wait(seconds):
            deadline = time.monotonic() + seconds
            while not stop() and time.monotonic() < deadline:
                stopped.wait(min(0.2, max(0, deadline - time.monotonic())))
        try:
            for sig in (signal.SIGTERM, signal.SIGINT):
                previous[sig] = signal.signal(sig, lambda *_: stopped.set())
            yield stop, wait
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            for item in (path, request):
                if item.exists() or item.is_symlink():
                    _secure_path(item, False)
                    item.unlink()


@contextmanager
def prevent_sleep(enabled):
    if not enabled:
        yield
        return
    if sys.platform != 'darwin':
        raise StorageError('Защита от сна поддерживается только на macOS.')
    ids = []
    try:
        cf = ctypes.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
        io = ctypes.CDLL('/System/Library/Frameworks/IOKit.framework/IOKit')
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        io.IOPMAssertionCreateWithName.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                                                   ctypes.POINTER(ctypes.c_uint32)]
        io.IOPMAssertionCreateWithName.restype = ctypes.c_int
        io.IOPMAssertionRelease.argtypes = [ctypes.c_uint32]
        for name in (b'PreventUserIdleSystemSleep', b'PreventSystemSleep'):
            kind = cf.CFStringCreateWithCString(None, name, 0x08000100)
            reason = cf.CFStringCreateWithCString(None, b'Telegram assistant service', 0x08000100)
            try:
                assertion = ctypes.c_uint32()
                if not kind or not reason or io.IOPMAssertionCreateWithName(kind, 255, reason, ctypes.byref(assertion)) != 0:
                    raise StorageError('macOS не разрешила защиту от сна; проверьте питание.')
                ids.append(assertion.value)
            finally:
                if kind:
                    cf.CFRelease(kind)
                if reason:
                    cf.CFRelease(reason)
        yield
    except OSError:
        raise StorageError('IOKit недоступен; защита от сна не создана.') from None
    finally:
        for assertion in ids:
            io.IOPMAssertionRelease(assertion)
