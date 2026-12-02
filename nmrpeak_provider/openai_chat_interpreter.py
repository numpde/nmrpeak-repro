"""Declare Peak's scientific interpretation tools for the shared conversation."""

def interpreter_tools(*, submit_description: str, value_schema: dict, report_description: str) -> list[dict]:
    """Advertise Peak's current typed submission and unverified report actions."""

    return [
        {
            "type": "function",
            "function": {
                "name": "submit_interpretation",
                "description": submit_description,
                "parameters": {
                    "type": "object",
                    "properties": {"value": value_schema},
                    "required": ["value"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "report_interpretation_problem",
                "description": report_description,
                "parameters": {
                    "type": "object",
                    "properties": {"message": {"type": "string"}},
                    "required": ["message"],
                    "additionalProperties": False,
                },
            },
        },
    ]
