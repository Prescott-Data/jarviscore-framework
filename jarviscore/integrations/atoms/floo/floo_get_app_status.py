async def floo_get_app_status(app_id: str, commit: str = "") -> dict:
    """Get a Floo app's deploy status, optionally for one commit. https://getfloo.com/docs/guides/mcp"""
    params = {"commit": commit} if commit else {}
    response = await nexus_call(
        "GET",
        f"https://api.getfloo.com/v1/apps/{app_id}/status",
        headers={"Content-Type": "application/json"},
        params=params,
    )
    if not response["ok"]:
        return {"success": False, "error": response["body"]}
    return {"success": True, "data": response["json"]}
