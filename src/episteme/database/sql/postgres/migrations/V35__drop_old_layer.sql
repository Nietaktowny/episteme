-- The tables and views of the command line, the TUI, the health checks and the first daily Anki answers are retired:
-- nothing writes or reads them any more. Their history is in bronze and silver, and their metrics in gold.
-- The migration history stays. No object of bronze, silver or gold depends on anything dropped here; without
-- CASCADE, the migration fails rather than take something along that does.
DROP VIEW
    action_events, activity_daily, alert_deliveries, anki_answers_counts_v1, anki_answers_daily_v1,
    anki_answers_status_v1, anki_card_details, anki_daily_reviews, anki_deck_retention, anki_deck_settings,
    anki_deck_summary, anki_due_forecast, anki_leeches, anki_note_tags, anki_streaks, anki_tag_summary, anki_today,
    daily_notes, dim_note, evergreen_anki_state, evergreen_notes, evergreen_placeholders, fact_events, fact_sync_runs,
    fact_violations, health_detections, health_events, health_findings, note_events, open_alerts, open_tasks,
    overdue_tasks, pkm_design_tree, project_notes, property_issues, property_usage, review_schedule, rule_limits,
    source_notes, source_topics, task_events, tasks_per_note, vault_notes, vault_tasks, weekly_reviews;

DROP FUNCTION anki_answers_daily_at_v1, anki_answers_day_v1, json_text_list, link_target, try_bigint, try_date,
    try_double, try_integer;

DROP TABLE
    anki_answers_daily_versions_v1, anki_answers_runs, anki_cards, anki_collection, anki_deck_options, anki_decks,
    anki_notes, anki_review_revisions, anki_reviews, dim_date, dim_event_type, dim_rule, dim_severity, events, notes,
    tasks;
