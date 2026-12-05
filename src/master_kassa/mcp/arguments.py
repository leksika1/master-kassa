import json
from pathlib import Path
from uuid import UUID

OPTIONAL_FIELDS = {
    "create_payment": {"metadata", "capture", "confirmation"},
    "create_invoice": {"metadata", "delivery_method", "locale"},
}


class ToolArguments:
    """Allow optional fields only when advertised by the selected tools/list snapshot."""

    def __init__(self, schema_path: Path | None = None):
        self.enabled: dict[str, set[str]] = {}
        if schema_path is not None:
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            tools = {tool["name"]: tool["inputSchema"] for tool in schema["tools"]}
            for name, optional in OPTIONAL_FIELDS.items():
                self.enabled[name] = optional.intersection(tools[name]["properties"])

    def build(self, name: str, arguments: dict) -> dict:
        excluded = OPTIONAL_FIELDS[name] - self.enabled.get(name, set())
        return {key: value for key, value in arguments.items() if key not in excluded}


def operation_reference(key: str) -> str:
    return f" [MK:{UUID(key)}]"


def matches_operation(data: dict, key: str) -> bool:
    metadata = data.get("metadata")
    if isinstance(metadata, dict) and "operation_key" in metadata:
        return metadata["operation_key"] == key
    description = data.get("description")
    return isinstance(description, str) and description.endswith(operation_reference(key))
