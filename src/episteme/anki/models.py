"""The decks and deck options of a collection, as bronze keeps them decoded."""


from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class AnkiModel(BaseModel):
    """Base of the Anki models: immutable, enums as their values, so a model dumps to what is stored."""

    model_config = ConfigDict(frozen=True, use_enum_values=True)


class AnkiDeck(AnkiModel):
    """A deck: its place in the tree and the scheduling options it uses. Its description is not read.

    Attributes:
        deck_id: Id of the deck.
        name: Full name, with ``::`` between the levels (``Languages::Polish``).
        parent_name: Name of the parent deck, or ``None`` for a top-level deck.
        is_filtered: Whether this is a filtered (custom study) deck, which borrows cards from others.
        options_id: Id of the options preset the deck uses (``None`` for a filtered deck).
        new_limit: This deck's own limit of new cards a day, if it overrides the preset's.
        review_limit: This deck's own limit of reviews a day, if it overrides the preset's.
        desired_retention: This deck's own desired retention (FSRS), if it overrides the preset's.

    Examples:
        >>> AnkiDeck(deck_id=1, name="Languages::Polish", parent_name="Languages", is_filtered=False, options_id=1).name
        'Languages::Polish'
    """

    deck_id: int
    name: str
    parent_name: str | None = None
    is_filtered: bool = False
    options_id: int | None = None
    new_limit: int | None = None
    review_limit: int | None = None
    desired_retention: float | None = None


class AnkiDeckOptions(AnkiModel):
    """An options preset: the scheduling options that decks share.

    Steps are in minutes. ``fsrs_params`` are the parameters FSRS was optimized to, empty if it
    never was. Intervals are in days.

    Examples:
        >>> AnkiDeckOptions(options_id=1, name="Default", new_per_day=20, reviews_per_day=200).learn_steps_minutes
        []
    """

    options_id: int
    name: str
    modified_at: datetime | None = None
    new_per_day: int = 0
    reviews_per_day: int = 0
    new_per_day_minimum: int = 0
    learn_steps_minutes: list[float] = Field(default_factory=list)
    relearn_steps_minutes: list[float] = Field(default_factory=list)
    graduating_interval_good_days: int = 0
    graduating_interval_easy_days: int = 0
    initial_ease_percent: int = 0
    easy_multiplier: float = 0.0
    hard_multiplier: float = 0.0
    lapse_multiplier: float = 0.0
    interval_multiplier: float = 0.0
    maximum_interval_days: int = 0
    minimum_lapse_interval_days: int = 0
    leech_threshold: int = 0
    leech_action: str | None = None
    bury_new: bool = False
    bury_reviews: bool = False
    bury_interday_learning: bool = False
    new_card_insert_order: str | None = None
    new_card_gather_priority: str | None = None
    new_card_sort_order: str | None = None
    review_order: str | None = None
    new_mix: str | None = None
    interday_learning_mix: str | None = None
    desired_retention: float | None = None
    historical_retention: float | None = None
    fsrs_params: list[float] = Field(default_factory=list)
    fsrs_params_version: int | None = None
    easy_days_percentages: list[float] = Field(default_factory=list)
    ignore_revlogs_before: str | None = None
