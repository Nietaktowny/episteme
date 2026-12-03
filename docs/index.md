# Episteme
Episteme is the historical view of my learning. It collects and validates data from my Obsidian vault and Anki
collection, refines it into history and defines my learning metrics. See [Responsibilities](responsibilities.md).


```python
from episteme import Episteme
from episteme.settings import EpistemeSettings, ObsidianSettings

settings = EpistemeSettings(obsidian=ObsidianSettings(vault_root="~/vault"))
episteme = Episteme(settings)
print(episteme.obsidian)
```

Anki statistics (never the content of the cards) can be synced into the same database: see [Anki](anki.md).

See the [API reference](reference/episteme.md) for details.
