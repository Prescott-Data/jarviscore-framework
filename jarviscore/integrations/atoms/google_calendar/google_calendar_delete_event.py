ATOM_POLICY = {"effect": "destructive", "approval": "required", "idempotency_fields": ["calendar_id", "event_id", "notify_guests"], "consequence": "Deletes the calendar event; any guests are emailed the cancellation unless notify_guests is false."}

async def google_calendar_delete_event(event_id: str, calendar_id: str='primary', notify_guests: bool=True) -> dict:
    """Calendar delete event via the google_calendar API.

    notify_guests: whether Google emails any guests the cancellation (default true).
    """
    _h = {}
    # Guests hear about the cancellation only when asked (sendUpdates), as with the invitation.
    resp = await nexus_call('DELETE', f'https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events/{event_id}', headers=_h, params={'sendUpdates': 'all' if notify_guests else 'none'})
    if resp['status_code'] == 204:
        return {'success': True, 'event_id': event_id, 'deleted': True}
    if not resp['ok']:
        return {'success': False, 'error': resp['body']}
    return {'success': True, 'event_id': event_id, 'deleted': True}
