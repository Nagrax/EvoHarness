"""Compatibility imports for installations upgrading from EvoHarness to Zale.

The canonical implementation is zale. Aliases share module objects, including
SQLAlchemy model metadata; importing both names never creates a second registry.
"""
import importlib
import importlib.abc
import importlib.util
import sys

from zale import __version__


class _AliasLoader(importlib.abc.Loader):
    def create_module(self, spec):
        return importlib.import_module('zale' + spec.name[len('evoharness'):])

    def exec_module(self, module):
        pass


class _AliasFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith('evoharness.') or fullname == 'evoharness.__main__':
            return None
        canonical = importlib.util.find_spec('zale' + fullname[len('evoharness'):])
        if canonical is None:
            return None
        return importlib.util.spec_from_loader(
            fullname, _AliasLoader(), is_package=canonical.submodule_search_locations is not None)


if not any(isinstance(finder, _AliasFinder) for finder in sys.meta_path):
    sys.meta_path.insert(0, _AliasFinder())
