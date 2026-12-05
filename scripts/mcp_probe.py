import asyncio
import json
from pathlib import Path

from master_kassa.config import Settings
from master_kassa.mcp.real import YooKassaMCP
from master_kassa.mcp.types import MCPError


async def main():
    settings = Settings()
    if settings.yookassa_mcp_token is None:
        raise SystemExit("Укажите YOOKASSA_MCP_TOKEN в окружении или в .env.")
    client = YooKassaMCP(settings.yookassa_mcp_token, settings.mcp_timeout_seconds, settings.mcp_read_attempts)
    try:
        schema = await client.list_tools()
    except MCPError:
        raise SystemExit("MCP-сервер не вернул список инструментов. Проверьте токен и доступность сервера.") from None
    destination = Path(__file__).resolve().parents[1] / "docs" / "mcp_tools_schema.json"
    temporary = destination.with_suffix(".json.tmp")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary.write_text(json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(destination)
    print(f"{len(schema['tools'])} инструментов → {destination}")


if __name__ == "__main__":
    asyncio.run(main())
