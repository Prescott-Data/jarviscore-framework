ATOM_POLICY = {
    "effect": "write",
    "approval": "never",
    "idempotency_fields": ["file_path", "dropbox_path", "overwrite"],
    "consequence": "Uploads one file to Dropbox and may overwrite an existing file at the target path.",
}


async def dropbox_upload_file(file_path: str, dropbox_path: str, overwrite: bool=True) -> dict:
    """Upload file. POST https://content.dropboxapi.com/2/files/upload"""
    import json
    try:
        mode = 'overwrite' if overwrite else 'add'
        with open(file_path, 'rb') as f:
            resp = await nexus_call('POST', 'https://content.dropboxapi.com/2/files/upload', headers={'Content-Type': 'application/octet-stream', 'Dropbox-API-Arg': json.dumps({'path': dropbox_path, 'mode': mode, 'autorename': True})}, data=f)
        if resp['status_code'] != 200:
            return {'success': False, 'data': None, 'error': f"Upload failed: {resp['status_code']} {resp['body']}"}
        return {'success': True, 'data': resp['json'], 'error': None}
    except Exception as e:
        return {'success': False, 'data': None, 'error': str(e)}
