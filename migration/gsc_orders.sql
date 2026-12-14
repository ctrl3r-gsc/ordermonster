CREATE TABLE IF NOT EXISTS public.gsc_order_command (
    actor text NOT NULL,
    request_id uuid NOT NULL,
    fingerprint text NOT NULL,
    result jsonb NOT NULL,
    PRIMARY KEY (actor, request_id)
);
