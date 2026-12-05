"""Reading the Markdown of an Obsidian vault: the frontmatter of a note, and its tasks (:mod:`episteme.obsidian.tasks`).

Episteme only reads the published copy of the vault. The current view of the vault and changes to it belong to
ObsidianMCP.
"""

import re

import yaml


class _FrontmatterLoader(yaml.SafeLoader):
    """Safe YAML loader that, like Obsidian, does not read ``12:00`` as a number.

    PyYAML follows YAML 1.1, where ``12:00`` is a base-60 integer (``720``) and
    ``1:30.5`` a base-60 float. Obsidian treats such values as text, so those
    forms are dropped; everything else resolves as in :func:`yaml.safe_load`.
    """


_FrontmatterLoader.yaml_implicit_resolvers = {
    first_char: [
        (tag, regexp)
        for tag, regexp in resolvers
        if tag not in ("tag:yaml.org,2002:int", "tag:yaml.org,2002:float")
    ]
    for first_char, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_FrontmatterLoader.add_implicit_resolver(
    "tag:yaml.org,2002:int",
    re.compile(
        r"""^(?:[-+]?0b[0-1_]+
        |[-+]?0[0-7_]+
        |[-+]?(?:0|[1-9][0-9_]*)
        |[-+]?0x[0-9a-fA-F_]+)$""",
        re.X,
    ),
    list("-+0123456789"),
)
_FrontmatterLoader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(
        r"""^(?:[-+]?(?:[0-9][0-9_]*)\.[0-9_]*(?:[eE][-+][0-9]+)?
        |\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?
        |[-+]?\.(?:inf|Inf|INF)
        |\.(?:nan|NaN|NAN))$""",
        re.X,
    ),
    list("-+0123456789."),
)


def split_frontmatter(content: str) -> tuple[str, str]:
    r"""Split a note into its frontmatter text and its body.

    The frontmatter is the text between the ``---`` that opens the note and the next ``---``.
    A note without a (closed) frontmatter block has an empty frontmatter and is all body.

    Args:
        content: Full note content.

    Returns:
        ``(frontmatter, body)``. The frontmatter is stripped; the body starts after the line
        that closes the frontmatter.

    Examples:
        >>> split_frontmatter("---\ntitle: A\n---\nBody")
        ('title: A', 'Body')
        >>> split_frontmatter("No frontmatter")
        ('', 'No frontmatter')
        >>> split_frontmatter("---\ntitle: A\nnever closed")
        ('', '---\ntitle: A\nnever closed')
    """
    if content.startswith("---"):
        end_index = content.find("---", 3)
        if end_index != -1:
            return content[3:end_index].strip(), content[end_index + 3:].removeprefix("\n")
    return "", content
