"""The projects the owner tags in a message (``@name``).

The app reads tags the same way to show where a message will go (xo-coworker,
``projectTags`` in ``core/services/world/conversation.js``): change both together.
"""

from __future__ import annotations

import re
from typing import Mapping

from services.cowork_agent import project_layout
from services.cowork_agent.storm.chats import project_folders, rows

#: What is quoted, not said: a code fence (one never closed runs to the end), then inline code.
_CODE = (re.compile(r"```[\s\S]*?(?:```|$)"), re.compile(r"`[^`\n]*`"))
_TAG = re.compile(r"(?:^|\s)@([A-Za-z0-9_.-]+)")


def project_names() -> dict[str, str]:
    """Each project's folder by the names a tag may use, in lower case: its
    folder's name, then its display name where no folder has it. Blocking."""
    names: dict[str, str] = {}
    for folder in project_folders():
        names.setdefault(folder.lower(), folder)
    for project in project_layout.list_projects():
        names.setdefault(project["display_name"].lower(), project["name"])
    names.pop(rows.WORKSPACE, None)         # @workspace is the chat itself
    return names


def tagged(text: str, names: Mapping[str, str]) -> list[str]:
    """The project folders ``text`` tags, each once, in the order written."""
    for code in _CODE:
        text = code.sub(" ", text)
    found = (names.get(word.rstrip(".-").lower()) for word in _TAG.findall(text))
    return list(dict.fromkeys(folder for folder in found if folder))
