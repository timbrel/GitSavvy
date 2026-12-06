"""Fingerprint Sublime color scheme resources without loading their contents."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from stat import S_ISREG

import sublime


def scheme_input_stamp(source: str, output_package: str) -> str | None:
    """Return None if an indexed resource has no trustworthy filesystem stamp."""
    stem = Path(source).stem
    modern = stem + '.sublime-color-scheme'
    own = 'Packages/User/{}/{}'.format(output_package, modern)
    files = [r for suffix in (modern, stem + '.tmTheme')
             for r in sublime.find_resources(suffix) if r != own]
    packages = Path(sublime.packages_path())
    installed = Path(sublime.installed_packages_path())
    bundled = Path(sublime.executable_path()).parent / 'Packages'
    stats: dict[Path, tuple[int, int] | None] = {}

    def file_stamp(path: Path) -> tuple[int, int] | None:
        if path not in stats:
            try:
                st = path.stat()
            except (FileNotFoundError, NotADirectoryError):
                stats[path] = None
            else:
                stats[path] = (st.st_mtime_ns, st.st_size) if S_ISREG(st.st_mode) else None
        return stats[path]

    inputs = []
    try:
        for resource in files:
            prefix, package, member = resource.split('/', 2)
            if prefix != 'Packages':
                return None
            loose = packages / package / member
            stamp = file_stamp(loose)
            if stamp is not None:
                inputs.append((resource, str(loose), stamp))
                continue

            # Sublime indexes virtual archive members. An installed package can
            # overlay a bundled package; track both containers if both exist.
            archive = package + '.sublime-package'
            containers = [(resource, str(path), sig) for path in (installed / archive, bundled / archive)
                          if (sig := file_stamp(path)) is not None]
            if not containers:
                return None
            inputs.extend(containers)
    except (OSError, ValueError):
        return None

    data = json.dumps((source, inputs), separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(data).hexdigest()
