"""Store of named SQL queries, kept as ``.sql`` files."""

from importlib.resources.abc import Traversable


class QueryStore:
    """Loads named SQL queries from the ``.sql`` files of a folder, one query in each file.

    Examples:
        >>> from importlib.resources import files
        >>> store = QueryStore(files("episteme.database") / "sql" / "postgres" / "queries")
        >>> "history_list" in store, "no_such_query" in store
        (True, False)
    """

    def __init__(self, location: Traversable):
        self.location = location
        self._cache: dict[str, str] = {}

    def __getitem__(self, name: str) -> str:
        """Get the SQL text of a query.

        Args:
            name: File name of the query without the ``.sql`` extension.

        Returns:
            The SQL text, stripped of surrounding whitespace.

        Raises:
            KeyError: If there is no such query file.
        """
        if name not in self._cache:
            resource = self.location.joinpath(f"{name}.sql")
            if not resource.is_file():
                raise KeyError(f"No query named '{name}' in '{self.location}'.")
            text = resource.read_text(encoding="utf-8").strip()
            self._cache[name] = text
        return self._cache[name]

    def __contains__(self, name: object) -> bool:
        """Whether a query with this name exists."""
        if not isinstance(name, str):
            return False
        try:
            self[name]
        except KeyError:
            return False
        return True

