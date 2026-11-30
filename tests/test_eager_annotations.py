"""Annotations must resolve on Python 3.12, where they are evaluated eagerly.

Python 3.14 evaluates annotations lazily, so an annotation naming something that was
never imported only fails once the image's Python 3.12 imports the module.
"""
import typing

from jarviscore.execution.coder_sandbox import GitHelper


def test_git_helper_annotations_resolve():
    hints = typing.get_type_hints(GitHelper.__init__)
    assert {"bash", "workspace_dir"} <= set(hints)
