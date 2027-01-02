-- Run as the queue owner after creating both private queues.
-- PGMQ 1.5.1 runs these operations with the caller's permissions.
GRANT USAGE ON SCHEMA pgmq TO neatjoy_app;

-- Sending inserts a message. Reading changes only its visibility and read count.
-- Both deletion and archiving remove the original message.
GRANT SELECT, DELETE, INSERT (vt, message, headers), UPDATE (vt, read_ct)
ON pgmq.q_ticket_execution, pgmq.q_ticket_events TO neatjoy_app;

-- Archiving returns the message ID. The app cannot read archived content.
GRANT INSERT (msg_id, read_ct, enqueued_at, vt, message, headers), SELECT (msg_id)
ON pgmq.a_ticket_execution, pgmq.a_ticket_events TO neatjoy_app;
