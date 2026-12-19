from starlette.responses import JSONResponse
from starlette.routing import Route


def machine_routes(hub, store, registry):
    path = "/api/orch/machine-keys"

    async def manage(request):
        keys = store.machine_keys
        async with hub.machine_lock:
            if request.method == "GET":
                machines = await keys.machines()
                for row in machines:
                    row["connected"] = registry.get_node(row["machine"]) is not None
                return JSONResponse(
                    dict(machines=machines, enabled=await keys.enabled())
                )
            try:
                body = await request.json()
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return JSONResponse({"error": "Invalid body"}, 400)
            close = []
            result = {}
            if request.url.path.endswith("/shared"):
                enabled = body.get("enabled")
                if not isinstance(enabled, bool):
                    return JSONResponse({"error": "Expected enabled"}, 400)
                await keys.switch(enabled)
                if not enabled:
                    close = [
                        row["machine"]
                        for row in await keys.machines()
                        if row["last_auth"] == "shared"
                    ]
            else:
                name = body.get("machine")
                if not isinstance(name, str) or not name.strip():
                    return JSONResponse({"error": "Expected machine"}, 400)
                key, used = await keys.change(
                    name, request.url.path.endswith("/remove")
                )
                if key:
                    result["key"] = key
                if used:
                    close.append(name)
            for name in close:
                node = registry.get_node(name)
                if node:
                    try:
                        await node.websocket.close(
                            code=4001, reason="credential revoked"
                        )
                    except (RuntimeError, OSError):
                        pass
            return JSONResponse(result, headers={"Cache-Control": "no-store"})

    return [
        Route(path, manage, methods=["GET", "POST"]),
        Route(path + "/remove", manage, methods=["POST"]),
        Route(path + "/shared", manage, methods=["POST"]),
    ]
