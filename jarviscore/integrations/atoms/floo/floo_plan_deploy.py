ATOM_POLICY = {
    "effect": "read",
    "approval": "never",
    "idempotency_fields": [],
    "consequence": "",
}


async def floo_plan_deploy(app: str) -> dict:
    """Plan a Floo deploy: ask Floo where an app's code lives and what call to make next; creates nothing. https://getfloo.com/docs/guides/mcp"""
    response = await nexus_call(
        "POST",
        "https://api.getfloo.com/v1/deploy/plan",
        headers={"Content-Type": "application/json"},
        json={"app": app},
    )
    if not response["ok"]:
        return {"success": False, "error": response["body"]}
    return {"success": True, "data": response["json"]}
