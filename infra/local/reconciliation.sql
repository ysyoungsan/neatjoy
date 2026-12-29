-- Run after Alembic. Leave existing Ticket types and pinned definitions alone.
DO $$
DECLARE
    investigation_id uuid;
BEGIN
    IF EXISTS (
        SELECT 1 FROM neatjoy.ticket_types
        WHERE key = 'reconciliation' AND (version = 1 OR is_active)
    ) THEN
        RETURN;
    END IF;

    INSERT INTO neatjoy.workflows (key, version, name, definition, is_active)
    VALUES ('reconciliation', 1, 'Investigate an interrupted Step', '{
        "schema_version": 3,
        "steps": [{
            "key": "reconcile_step",
            "type": "function",
            "handler": "reconcile_step",
            "inputs": [{"key": "ticket_progress", "source": "state"}],
            "recovery": {"policy": "manual"}
        }]
    }', true)
    RETURNING id INTO investigation_id;

    INSERT INTO neatjoy.ticket_types (key, version, name, job_plan, is_active)
    VALUES ('reconciliation', 1, 'Reconcile an interrupted Step',
        jsonb_build_object('jobs', jsonb_build_array(jsonb_build_object(
            'name', 'Investigate Step result', 'workflow_id', investigation_id
        ))), true);
END $$;
