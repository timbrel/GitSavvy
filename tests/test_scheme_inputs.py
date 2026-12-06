from pathlib import Path
import tempfile
import unittest

import sublime

from GitSavvy.core.scheme_inputs import scheme_input_stamp
from GitSavvy.tests.mockito import unstub, when


class TestSchemeInputStamp(unittest.TestCase):
    def test_loose_files_archives_and_resource_membership(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            packages = root / 'UserData' / 'Packages'
            installed = root / 'Installed Packages'
            bundled = root / 'Packages'
            for directory in (packages, installed, bundled):
                directory.mkdir(parents=True)
            self.addCleanup(unstub)
            when(sublime).packages_path().thenReturn(str(packages))
            when(sublime).installed_packages_path().thenReturn(str(installed))
            when(sublime).executable_path().thenReturn(str(root / 'sublime_text'))

            name = 'Example.sublime-color-scheme'
            resources = ['Packages/Stock/' + name]
            when(sublime).find_resources(name).thenReturn(resources)
            when(sublime).find_resources('Example.tmTheme').thenReturn([])

            def stamp():
                return scheme_input_stamp(name, 'GitSavvy')

            self.assertIsNone(stamp())  # Indexed but not yet accessible: never a cache hit.
            (bundled / 'Stock.sublime-package').write_bytes(b'v1')
            original = stamp()
            self.assertIsNotNone(original)
            own = 'Packages/User/GitSavvy/' + name
            resources.append(own)
            self.assertEqual(stamp(), original)

            archive = installed / 'Stock.sublime-package'
            archive.write_bytes(b'installed')
            installed_stamp = stamp()
            self.assertNotEqual(installed_stamp, original)
            archive.write_bytes(b'installed update')
            self.assertNotEqual(stamp(), installed_stamp)
            archive.unlink()
            self.assertEqual(stamp(), original)

            # A new contributor matters even if no previously known file changed.
            loose = packages / 'User' / 'OtherPlugin' / name
            loose.parent.mkdir(parents=True)
            loose.write_text('{}')
            resources.append('Packages/User/OtherPlugin/' + name)
            with_override = stamp()
            self.assertNotEqual(with_override, original)
            loose.write_text('{"rules": []}')
            self.assertNotEqual(stamp(), with_override)
            resources.pop()
            self.assertEqual(stamp(), original)
