-- Trial data for prepare_quote. Keep both versions inactive pending owner approval.
DO $$
DECLARE
    drafts CONSTANT jsonb := '{
        "service_rules": {
            "frequency": "one_off",
            "service_area": {"country_code": "AU", "postcodes": []},
            "automatic_quote_services": ["regular_bathroom_cleaning", "deep_bathroom_cleaning"],
            "review_only_services": ["shower_only"],
            "max_bathrooms_for_auto_quote": 3,
            "review_if_condition_flags_present": true
        },
        "pricing_rules": {
            "currency": "AUD",
            "rates": [
                {"service": "regular_bathroom_cleaning", "bathroom_count": 1, "total_minor": 8900},
                {"service": "regular_bathroom_cleaning", "bathroom_count": 2, "total_minor": 14900,
                 "estimated_duration_minutes": 120},
                {"service": "regular_bathroom_cleaning", "bathroom_count": 3, "total_minor": 20900},
                {"service": "deep_bathroom_cleaning", "bathroom_count": 1, "total_minor": 13900},
                {"service": "deep_bathroom_cleaning", "bathroom_count": 2, "total_minor": 24900},
                {"service": "deep_bathroom_cleaning", "bathroom_count": 3, "total_minor": 34900}
            ]
        }
    }';
BEGIN
    INSERT INTO neatjoy.context_items (key, version, kind, content_json, is_active)
    SELECT key, 1, 'rule', value, false FROM jsonb_each(drafts)
    ON CONFLICT (key, version) DO NOTHING;

    -- A rerun preserves activation and newer versions. Reject conflicting v1 data atomically.
    IF EXISTS (
        SELECT 1 FROM neatjoy.context_items
        WHERE version = 1 AND drafts ? key
          AND (kind <> 'rule' OR content_json <> drafts -> key)
    ) THEN
        RAISE EXCEPTION 'Booking rule version 1 already exists with different content';
    END IF;
END $$;
