# 走真正的 MCP stdio 通道：列工具、调 status
import asyncio, os, sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
async def main():
    env = dict(os.environ, KICAD_PCB=sys.argv[1], KICAD_API_SOCKET=sys.argv[2], PYTHONIOENCODING="utf-8")
    sp = StdioServerParameters(command=sys.executable, args=[os.path.join(os.path.dirname(__file__), "server.py")], env=env)
    async with stdio_client(sp) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = await s.list_tools()
            print("工具", len(tools.tools), [t.name for t in tools.tools])
            res = await s.call_tool("status", {})
            print(res.content[0].text[:400])
            res = await s.call_tool("view", {"box": [-14, 14, -16, 14], "layers": ["B.Cu"]})
            print("view 返回", [c.type for c in res.content])
asyncio.run(main())
