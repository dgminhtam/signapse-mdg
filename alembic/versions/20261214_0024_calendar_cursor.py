"""Order committed calendar changes independently of provider timestamps."""

from alembic import op

revision = "20261214_0024"
down_revision = "20261213_0023"


def upgrade() -> None:
    op.execute("CREATE SEQUENCE calendar_change_seq")
    op.execute("""ALTER TABLE economic_calendar_events ADD COLUMN change_id bigint
        NOT NULL DEFAULT nextval('calendar_change_seq') UNIQUE""")
    # Acquire before allocating any IDs, including defaults on multi-row INSERT.
    op.execute("""CREATE FUNCTION lock_calendar_writes() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(20261214, 24);
            RETURN NULL;
        END $$""")
    op.execute("""CREATE TRIGGER calendar_writer BEFORE INSERT OR UPDATE ON economic_calendar_events
        FOR EACH STATEMENT EXECUTE FUNCTION lock_calendar_writes()""")
    op.execute("""CREATE FUNCTION mark_calendar_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF (NEW.calendar_type, NEW.external_event_id, NEW.name, NEW.currency, NEW.impact,
                NEW.scheduled_at, NEW.actual, NEW.forecast, NEW.previous, NEW.revision,
                NEW.actual_better_worse, NEW.revision_better_worse, NEW.description, NEW.news_url,
                NEW.provenance->>'status', NEW.provenance->>'excluded_reason')
            IS DISTINCT FROM
               (OLD.calendar_type, OLD.external_event_id, OLD.name, OLD.currency, OLD.impact,
                OLD.scheduled_at, OLD.actual, OLD.forecast, OLD.previous, OLD.revision,
                OLD.actual_better_worse, OLD.revision_better_worse, OLD.description, OLD.news_url,
                OLD.provenance->>'status', OLD.provenance->>'excluded_reason') THEN
                NEW.change_id := nextval('calendar_change_seq');
            END IF;
            RETURN NEW;
        END $$""")
    op.execute("""CREATE TRIGGER calendar_change BEFORE UPDATE ON economic_calendar_events
        FOR EACH ROW EXECUTE FUNCTION mark_calendar_change()""")


def downgrade() -> None:
    op.execute("DROP TRIGGER calendar_change ON economic_calendar_events")
    op.execute("DROP TRIGGER calendar_writer ON economic_calendar_events")
    op.execute("DROP FUNCTION mark_calendar_change()")
    op.execute("DROP FUNCTION lock_calendar_writes()")
    op.execute("ALTER TABLE economic_calendar_events DROP COLUMN change_id")
    op.execute("DROP SEQUENCE calendar_change_seq")
