"""Generate the frontend's financial wire types from FastAPI's public schemas."""
import json
from pathlib import Path

CLIENT_TYPES = (
    "FinancialRecordOut", "InvoiceDetail", "InvoiceOut", "PaymentOut",
    "PortalInvoice", "PortalPayment", "PortalPaymentOptions", "PortalPaymentOptionsAll",
    "PortalPaymentSubmission", "PortalSalesHistory", "PortalSummary",
)


def render(schemas: dict) -> str:
    declarations: dict[str, str] = {}

    def ts(schema: dict) -> str:
        if "$ref" in schema:
            name = schema["$ref"].rsplit("/", 1)[-1]
            declare(name)
            return name
        if members := schema.get("anyOf") or schema.get("oneOf"):
            return " | ".join(ts(member) for member in members)
        if members := schema.get("allOf"):
            return " & ".join(ts(member) for member in members)
        if "enum" in schema:
            return " | ".join(json.dumps(value) for value in schema["enum"])
        if schema.get("type") == "array":
            return f"Array<{ts(schema['items'])}>"
        if schema.get("type") == "object":
            required = set(schema.get("required", []))
            if "properties" in schema:
                fields = [f"  {field}{'' if field in required else '?'}: {ts(value)};"
                          for field, value in schema["properties"].items()]
                return "{\n" + "\n".join(fields) + "\n}"
            return f"Record<string, {ts(schema.get('additionalProperties') or {})}>"
        return {"integer": "number", "number": "number", "string": "string",
                "boolean": "boolean", "null": "null"}.get(schema.get("type") or "", "unknown")

    def declare(name: str) -> None:
        if name not in declarations:
            declarations[name] = ""
            declarations[name] = f"export type {name} = {ts(schemas[name])};\n"

    for model in CLIENT_TYPES:
        declare(model)
    return "// Generated with python -m app.openapi_client.\n\n" + "\n".join(
        declarations[name] for name in sorted(declarations)
    )


def destination() -> Path:
    return Path(__file__).resolve().parents[2] / "frontend/src/api/financialContracts.ts"


if __name__ == "__main__":
    from app.main import app

    destination().write_text(render(app.openapi()["components"]["schemas"]), encoding="utf-8")
