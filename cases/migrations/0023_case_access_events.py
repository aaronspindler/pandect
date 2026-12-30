"""Reauthorize idle case streams as soon as access changes commit."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("cases", "0022_brief_revisions")]

    operations = [
        migrations.RunSQL(
            # Use the previous case for removal, reassignment or a role change.
            # NOTIFY is delivered on commit without changing any inventory.
            """
            CREATE TRIGGER notify_membership_update AFTER UPDATE ON cases_casemembership
                REFERENCING OLD TABLE AS changed FOR EACH STATEMENT
                EXECUTE FUNCTION pandect_notify_case_activity();
            CREATE TRIGGER notify_membership_delete AFTER DELETE ON cases_casemembership
                REFERENCING OLD TABLE AS changed FOR EACH STATEMENT
                EXECUTE FUNCTION pandect_notify_case_activity();

            CREATE FUNCTION pandect_notify_case_access() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'DELETE' OR OLD.owner_id IS DISTINCT FROM NEW.owner_id
                    OR OLD.deletion_requested_at IS DISTINCT FROM
                       NEW.deletion_requested_at
                THEN
                    PERFORM pg_notify('pandect_case_activity', OLD.id::text);
                END IF;
                RETURN NULL;
            END $$;
            CREATE TRIGGER notify_case_access
                AFTER DELETE OR UPDATE OF owner_id, deletion_requested_at ON cases_case
                FOR EACH ROW EXECUTE FUNCTION pandect_notify_case_access();
            """,
            """
            DROP TRIGGER notify_case_access ON cases_case;
            DROP FUNCTION pandect_notify_case_access();
            DROP TRIGGER notify_membership_delete ON cases_casemembership;
            DROP TRIGGER notify_membership_update ON cases_casemembership;
            """,
        ),
    ]
