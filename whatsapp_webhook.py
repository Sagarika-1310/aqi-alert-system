# whatsapp_webhook.py
import hashlib
import hmac
import logging
import os
import re
from datetime import datetime

from flask import Flask, request

from src.collectors.aqi_collector import AQICollector
from src.notifiers.whatsapp_notifier import WhatsAppNotifier
from src.reports import (
    reading_location_name,
    build_daily_report_data,
    build_daily_report_pdf,
)
from src.storage.db_manager import DatabaseManager
from src.utils import (
    get_aqi_category,
    get_aqi_color,
    get_env_variable,
    load_config,
    mask_phone,
    setup_logging,
)

config = load_config()
setup_logging(config)
logger = logging.getLogger(__name__)

db = DatabaseManager(config['database']['url'])

source = os.getenv('AQI_SOURCE', 'openweather')
aqi_config = config['aqi']['source'][source]
collector = AQICollector(
    api_key=get_env_variable('AQI_API_KEY'),
    source=source,
    url=aqi_config['url'],
    location=aqi_config['location']
)
notifier = WhatsAppNotifier(config)

VERIFY_TOKEN = os.getenv('WHATSAPP_VERIFY_TOKEN')
APP_SECRET = os.getenv('WHATSAPP_APP_SECRET')
WEBHOOK_PATH = os.getenv('WHATSAPP_WEBHOOK_PATH', '/webhook/whatsapp')

app = Flask(__name__)

# Tracks what each user is waiting for. Values:
#   awaiting_source_aqi / awaiting_source_report - chose menu option, pick new vs saved location
#   awaiting_location / awaiting_report_location   - waiting for a WhatsApp location pin
#   awaiting_save_decision                         - asked whether to save the shared location
#   awaiting_location_name                         - waiting for an optional location name
#   awaiting_delete_choice                         - at 5 saved locations, picking one to delete
#   awaiting_delete_only                            - managing saved locations, picking one to delete
#   awaiting_manage_locations                       - manage-locations menu (add or delete)
#   awaiting_manage_location                        - manage flow: waiting for a pin to save only
#   awaiting_saved_pick_aqi / awaiting_saved_pick_report - waiting for a saved-location list pick
user_states = {}

# Holds the coordinates of a location the user may want to save
pending_locations = {}


def _valid_signature() -> bool:
    if not APP_SECRET:
        logger.warning('WHATSAPP_APP_SECRET is not set; skipping webhook signature verification')
        return True

    signature = request.headers.get('X-Hub-Signature-256', '')
    expected = 'sha256=' + hmac.new(
        APP_SECRET.encode('utf-8'),
        request.get_data(),
        hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(signature, expected)


def _verify_webhook():
    if (
        request.args.get('hub.mode') == 'subscribe'
        and VERIFY_TOKEN
        and request.args.get('hub.verify_token') == VERIFY_TOKEN
    ):
        return request.args.get('hub.challenge', ''), 200
    return 'Forbidden', 403


CHECK_AQI_KEYWORDS = {
    '1', 'check aqi', 'check current aqi', 'current aqi', 'aqi', 'check'
}
DAILY_REPORT_KEYWORDS = {
    '2', 'daily report', 'report', 'daily'
}


def _resolve_recipient(message: dict, contact_phone: str = None):
    sender = message.get('from') or contact_phone
    recipient = notifier.normalize_phone(sender) if sender else None

    if not recipient or not (8 <= len(recipient) <= 15):
        logger.warning(f'Could not resolve a valid WhatsApp phone number from message: {message.get("id")}')
        return None
    return recipient


def _prompt_location(recipient: str, purpose: str = 'aqi'):
    if purpose == 'report':
        notifier.send_message(
            recipient,
            'Please send your location from WhatsApp and I will generate your 24-hour AQI report.'
        )
    else:
        notifier.send_message(
            recipient,
            'Please send your current location from WhatsApp and I will check the AQI there.'
        )


def _send_report_for_location(recipient: str, latitude: float, longitude: float, location_name: str = None):
    if not notifier.daily_report_enabled:
        notifier.send_message(recipient, 'Daily reports are currently disabled.')
        return

    readings = collector.fetch_aqi_history(latitude, longitude, hours=24, name=location_name)
    for reading in readings:
        reading['category'] = get_aqi_category(reading['aqi'])
        reading['color'] = get_aqi_color(reading['aqi'])

    if not readings:
        notifier.send_message(
            recipient,
            'No AQI data is available for that location yet. Please try again later.'
        )
        return

    pdf_bytes = None
    try:
        pdf_bytes = build_daily_report_pdf(readings)
    except Exception as e:
        logger.error(f'Failed to build daily report PDF: {e}', exc_info=True)

    if pdf_bytes:
        filename = _report_filename(readings)
        location_name = reading_location_name(readings)
        caption = '📊 24 Hrs AQI Report'
        if location_name:
            caption += f' — {location_name}'
        media_id = notifier.upload_media(pdf_bytes, filename, 'application/pdf')
        if media_id and notifier.send_document(
            recipient,
            media_id,
            filename,
            caption=caption
        ):
            return
        logger.warning('PDF report delivery failed, falling back to text report')

    report_data = build_daily_report_data(readings)
    if not report_data:
        notifier.send_message(
            recipient,
            'No AQI data is available for that location yet. Please try again later.'
        )
        return
    notifier.send_daily_report(report_data, [recipient])


def _report_filename(readings: list) -> str:
    """Build a PDF filename that includes the location name when available."""
    location = readings[-1].get('location') if readings else None
    label = ''
    if isinstance(location, dict):
        label = location.get('name') or ''
        if not label and location.get('latitude') is not None and location.get('longitude') is not None:
            label = f"{location['latitude']}_{location['longitude']}"
    elif isinstance(location, str):
        label = location
    label = re.sub(r'[^A-Za-z0-9_-]+', '_', label).strip('_')[:50]
    suffix = f"_{label}" if label else ''
    return f"aqi_report{suffix}_{datetime.now().strftime('%Y%m%d_%H%M')}.pdf"


def _prompt_location_for_save(recipient: str):
    """Ask the user to share a location pin purely for saving it."""
    notifier.send_message(
        recipient,
        'Please send the location you want to save from WhatsApp.'
    )


def _prompt_location_source(recipient: str, purpose: str):
    """Ask the user to either share a new location or pick a saved one."""
    user_states[recipient] = f'awaiting_source_{purpose}'
    notifier.send_interactive_buttons(
        recipient,
        'Please choose how you want to share your location:',
        [
            {'id': 'new_location', 'title': 'Send new location'},
            {'id': 'saved_locations', 'title': 'Saved locations'},
            {'id': 'back_menu', 'title': 'Main menu'},
        ],
    )


def _route_menu_choice(recipient: str, choice: str):
    if choice == 'check_aqi':
        _prompt_location_source(recipient, 'aqi')
    elif choice == 'daily_report':
        _prompt_location_source(recipient, 'report')
    elif choice == 'manage_locations':
        _show_manage_locations_menu(recipient)
    else:
        user_states.pop(recipient, None)
        notifier.send_main_menu(recipient)


def _handle_text_message(recipient: str, body: str):
    text = (body or '').strip().lower()
    state = user_states.get(recipient)

    if state == 'awaiting_location_name':
        _handle_location_name_input(recipient, body)
        return
    if state in ('awaiting_delete_choice', 'awaiting_delete_only'):
        _handle_delete_choice_text(recipient, text)
        return

    if text in CHECK_AQI_KEYWORDS:
        _prompt_location_source(recipient, 'aqi')
    elif text in DAILY_REPORT_KEYWORDS:
        _prompt_location_source(recipient, 'report')
    else:
        # Greetings (hi, hello, ...) and any other text get the main menu
        user_states.pop(recipient, None)
        notifier.send_main_menu(recipient)


def _run_aqi_check(recipient: str, latitude: float, longitude: float,
                   location_name: str = None, location_address: str = None):
    """Fetch current AQI for a location, store the reading and reply."""
    db.upsert_subscriber_location(
        whatsapp_number=recipient,
        latitude=latitude,
        longitude=longitude,
        location_name=location_name,
        location_address=location_address
    )

    reading = collector.fetch_aqi_for_location(latitude, longitude, location_name)
    if not reading:
        notifier.send_message(recipient, 'I could not fetch AQI data for that location right now. Please try again later.')
        return

    reading['category'] = get_aqi_category(reading['aqi'])
    reading['color'] = get_aqi_color(reading['aqi'])

    try:
        db.save_aqi_reading(reading)
    except Exception as e:
        logger.error(f'Failed to save location AQI reading: {e}')

    notifier.send_aqi_status(recipient, reading)


def _offer_save_location(recipient: str, latitude: float, longitude: float,
                         location_name: str = None, location_address: str = None):
    """Ask the user whether they want to save the location they just shared."""
    pending_locations[recipient] = {
        'latitude': latitude,
        'longitude': longitude,
        'name': location_name,
        'address': location_address,
    }
    user_states[recipient] = 'awaiting_save_decision'
    notifier.send_interactive_buttons(
        recipient,
        'Would you like to save this location for quick access later?',
        [
            {'id': 'save_location', 'title': 'Save location'},
            {'id': 'skip_save', 'title': 'No thanks'},
        ],
    )


def _handle_save_decision(recipient: str, wants_save: bool):
    user_states.pop(recipient, None)

    if not wants_save:
        pending_locations.pop(recipient, None)
        notifier.send_main_menu(recipient)
        return

    if db.count_saved_locations(recipient) >= db.MAX_SAVED_LOCATIONS:
        _start_delete_flow(recipient)
        return

    _ask_location_name(recipient)


def _location_list_rows(locations, prefix: str) -> list:
    return [
        {
            'id': f'{prefix}_{loc.id}',
            'title': (loc.name or 'Saved location')[:24],
            'description': f'{loc.latitude:.4f}, {loc.longitude:.4f}',
        }
        for loc in locations
    ]


def _start_delete_flow(recipient: str):
    """User is at the 5-location limit: offer to delete one, then continue saving."""
    saved = db.get_saved_locations(recipient)
    user_states[recipient] = 'awaiting_delete_choice'
    notifier.send_interactive_list(
        recipient,
        f'⚠️ You can save up to {db.MAX_SAVED_LOCATIONS} locations and already have '
        f'{len(saved)}. Choose one to delete so you can add the new location, '
        'or reply "cancel".',
        'Delete',
        _location_list_rows(saved, 'del'),
    )


def _ask_location_name(recipient: str):
    user_states[recipient] = 'awaiting_location_name'
    notifier.send_message(
        recipient,
        "Great! Send a name for this location (e.g. Home, Office), "
        "reply 'skip' to save it without a name, or 'cancel' to go back."
    )


def _handle_location_name_input(recipient: str, body: str):
    name = (body or '').strip()
    if name.lower() == 'cancel':
        pending_locations.pop(recipient, None)
        user_states.pop(recipient, None)
        notifier.send_message(recipient, 'Okay, I will not save the new location.')
        notifier.send_main_menu(recipient)
        return
    if name.lower() in ('skip', '-', 'none'):
        name = None
    elif len(name) > 100:
        name = name[:100]

    pending = pending_locations.get(recipient)
    user_states.pop(recipient, None)
    if not pending:
        notifier.send_main_menu(recipient)
        return

    try:
        location = db.add_saved_location(
            whatsapp_number=recipient,
            name=name,
            latitude=pending['latitude'],
            longitude=pending['longitude']
        )
    except ValueError:
        # Still at the limit (e.g. locations were added meanwhile)
        _start_delete_flow(recipient)
        return

    pending_locations.pop(recipient, None)
    label = location.name or f"{location.latitude:.4f}, {location.longitude:.4f}"
    notifier.send_message(recipient, f'✅ Location saved as "{label}".')
    notifier.send_main_menu(recipient)


def _handle_delete_choice_text(recipient: str, text: str):
    state = user_states.get(recipient)
    if text == 'done' and state == 'awaiting_delete_only':
        user_states.pop(recipient, None)
        notifier.send_message(recipient, 'Okay, done managing saved locations.')
        notifier.send_main_menu(recipient)
        return
    if text == 'cancel':
        pending_locations.pop(recipient, None)
        user_states.pop(recipient, None)
        if state == 'awaiting_delete_only':
            notifier.send_message(recipient, 'Okay, no location was deleted.')
        else:
            notifier.send_message(recipient, 'Okay, I will not save the new location.')
        notifier.send_main_menu(recipient)
        return

    saved = db.get_saved_locations(recipient)
    if text.isdigit():
        index = int(text) - 1
        if 0 <= index < len(saved):
            _handle_delete_selection(recipient, saved[index].id)
            return
    notifier.send_message(
        recipient,
        'Please choose a location from the list above, '
        'or reply "done" / "cancel".'
    )


def _handle_delete_pick(recipient: str, location_id: int):
    _handle_delete_selection(recipient, location_id)


def _handle_delete_selection(recipient: str, location_id: int):
    """Delete a saved location picked from a list, then continue the flow."""
    if user_states.get(recipient) == 'awaiting_delete_only':
        if not db.delete_saved_location(recipient, location_id):
            notifier.send_message(recipient, 'I could not find that saved location.')
            _show_locations_for_delete(recipient)
            return
        notifier.send_message(recipient, '🗑️ Location deleted.')
        remaining = db.get_saved_locations(recipient)
        if remaining:
            _show_locations_for_delete(recipient)
        else:
            user_states.pop(recipient, None)
            notifier.send_message(recipient, 'All saved locations have been deleted.')
            notifier.send_main_menu(recipient)
        return
    _delete_and_continue_save(recipient, location_id)


def _show_manage_locations_menu(recipient: str):
    """Manage-locations menu: add a new location or delete saved ones."""
    user_states[recipient] = 'awaiting_manage_locations'
    notifier.send_interactive_buttons(
        recipient,
        'Manage your saved locations:',
        [
            {'id': 'add_location', 'title': 'Add new location'},
            {'id': 'delete_location', 'title': 'Delete location'},
            {'id': 'back_menu', 'title': 'Main menu'},
        ],
    )


def _show_locations_for_delete(recipient: str):
    """Let the user delete saved locations, one pick at a time, until 'done'."""
    saved = db.get_saved_locations(recipient)
    if not saved:
        notifier.send_message(recipient, 'You have no saved locations to delete.')
        notifier.send_main_menu(recipient)
        return

    user_states[recipient] = 'awaiting_delete_only'
    notifier.send_interactive_list(
        recipient,
        'Select a location to delete. Pick another to delete more, '
        'or reply "done" when finished / "cancel" to abort:',
        'Delete',
        _location_list_rows(saved, 'del'),
    )


def _delete_and_continue_save(recipient: str, location_id: int):
    if not db.delete_saved_location(recipient, location_id):
        notifier.send_message(recipient, 'I could not find that saved location. Please try again.')
        _start_delete_flow(recipient)
        return
    notifier.send_message(recipient, '🗑️ Location deleted.')
    _ask_location_name(recipient)


def _show_saved_locations(recipient: str, purpose: str):
    saved = db.get_saved_locations(recipient)
    if not saved:
        notifier.send_message(recipient, 'You have no saved locations yet. Please send a new location.')
        _prompt_location_source(recipient, purpose)
        return

    user_states[recipient] = f'awaiting_saved_pick_{purpose}'
    notifier.send_interactive_list(
        recipient,
        'Select a saved location, or reply "cancel" to go back:',
        'Choose',
        _location_list_rows(saved, 'loc'),
    )


def _handle_saved_pick(recipient: str, location_id: int, purpose: str):
    user_states.pop(recipient, None)
    location = db.get_saved_location(recipient, location_id)
    if not location:
        notifier.send_message(recipient, 'I could not find that saved location. Please try again.')
        return

    if purpose == 'report':
        _send_report_for_location(
            recipient, location.latitude, location.longitude, location.name
        )
    else:
        _run_aqi_check(
            recipient,
            location.latitude,
            location.longitude,
            location.name,
            None
        )
    notifier.send_message(
        recipient,
        '💡 Type "hi" anytime to restart the conversation.'
    )


def _route_interactive_reply(recipient: str, reply_id: str):
    state = user_states.get(recipient)
    purpose = 'report' if state in ('awaiting_source_report', 'awaiting_saved_pick_report') else 'aqi'

    if reply_id in ('check_aqi', 'daily_report', 'manage_locations'):
        _route_menu_choice(recipient, reply_id)
    elif reply_id == 'new_location':
        user_states[recipient] = 'awaiting_report_location' if purpose == 'report' else 'awaiting_location'
        _prompt_location(recipient, purpose)
    elif reply_id == 'saved_locations':
        _show_saved_locations(recipient, purpose)
    elif reply_id == 'add_location':
        user_states[recipient] = 'awaiting_manage_location'
        _prompt_location_for_save(recipient)
    elif reply_id == 'delete_location':
        _show_locations_for_delete(recipient)
    elif reply_id == 'save_location':
        _handle_save_decision(recipient, True)
    elif reply_id == 'skip_save':
        _handle_save_decision(recipient, False)
    elif reply_id and reply_id.startswith('loc_'):
        try:
            _handle_saved_pick(recipient, int(reply_id[4:]), purpose)
        except ValueError:
            notifier.send_main_menu(recipient)
    elif reply_id and reply_id.startswith('del_'):
        try:
            _handle_delete_pick(recipient, int(reply_id[4:]))
        except ValueError:
            notifier.send_main_menu(recipient)
    else:
        user_states.pop(recipient, None)
        notifier.send_main_menu(recipient)


def _handle_location(message: dict, recipient: str):
    if message.get('type') != 'location':
        _prompt_location(recipient)
        return

    location = message.get('location') or {}
    try:
        latitude = float(location.get('latitude'))
        longitude = float(location.get('longitude'))
    except (TypeError, ValueError):
        notifier.send_message(recipient, 'I could not read that location. Please send your current location again.')
        return

    location_name = location.get('name')
    location_address = location.get('address')

    state = user_states.pop(recipient, None)
    if state == 'awaiting_manage_location':
        # Manage-locations "add" flow: save the pin only, no AQI check
        pending_locations[recipient] = {
            'latitude': latitude,
            'longitude': longitude,
            'name': location_name,
            'address': location_address,
        }
        if db.count_saved_locations(recipient) >= db.MAX_SAVED_LOCATIONS:
            _start_delete_flow(recipient)
        else:
            _ask_location_name(recipient)
        return
    if state in ('awaiting_report_location', 'awaiting_source_report'):
        _send_report_for_location(recipient, latitude, longitude, location_name)
        _offer_save_location(recipient, latitude, longitude, location_name, location_address)
        return

    _run_aqi_check(recipient, latitude, longitude, location_name, location_address)
    _offer_save_location(recipient, latitude, longitude, location_name, location_address)


def _handle_message(message: dict, contact_phone: str = None):
    recipient = _resolve_recipient(message, contact_phone)
    if not recipient:
        return

    message_type = message.get('type')

    if message_type == 'location':
        _handle_location(message, recipient)
    elif message_type == 'interactive':
        interactive = message.get('interactive') or {}
        button_reply = interactive.get('button_reply') or {}
        list_reply = interactive.get('list_reply') or {}
        reply_id = button_reply.get('id') or list_reply.get('id')
        _route_interactive_reply(recipient, reply_id)
    elif message_type == 'text':
        _handle_text_message(recipient, (message.get('text') or {}).get('body'))
    else:
        _prompt_location(recipient)


def _handle_webhook_payload(payload: dict):
    for entry in payload.get('entry', []):
        for change in entry.get('changes', []):
            value = change.get('value', {})
            contacts = value.get('contacts', [])
            contact_phone = contacts[0].get('wa_id') if contacts else None

            for message in value.get('messages', []):
                try:
                    _handle_message(message, contact_phone)
                except Exception as e:
                    logger.error(f'Error handling WhatsApp message {message.get("id")}: {e}', exc_info=True)


@app.route(WEBHOOK_PATH, methods=['GET', 'POST'])
def whatsapp_webhook():
    if request.method == 'GET':
        return _verify_webhook()

    if not _valid_signature():
        return 'Invalid signature', 403

    payload = request.get_json(silent=True) or {}
    _handle_webhook_payload(payload)
    return 'EVENT_RECEIVED', 200


if __name__ == '__main__':
    host = os.getenv('WEBHOOK_HOST', '0.0.0.0')
    port = int(os.getenv('WEBHOOK_PORT', '5001'))
    logger.info(f'Starting WhatsApp webhook on http://{host}:{port}{WEBHOOK_PATH}')
    app.run(host=host, port=port, debug=False)
