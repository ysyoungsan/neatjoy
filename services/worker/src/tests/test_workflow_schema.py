from backend_core.schemas.workflow import WorkflowDefinition


def test_valid_workflow():
    data = {
        "schema_version": 2,
        "steps": [
            {
                "key": "assess_condition",
                "type": "agent",
                "handler": "assess_condition",
                "transitions": {
                    "regular": "generate_quote",
                    "requires_review": "owner_review",
                },
            },
            {
                "key": "owner_review",
                "type": "approval",
                "handler": "request_owner_approval",
                "transitions": {
                    "approved": "generate_quote",
                    "rejected": "$declined",
                },
            },
            {
                "key": "generate_quote",
                "type": "function",
                "handler": "generate_quote",
            },
        ],
    }

    definition = WorkflowDefinition.model_validate(data)

    assert len(definition.steps) == 3