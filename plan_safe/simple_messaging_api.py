# pylint: disable=no-member, line-too-long

import importlib
import json
import traceback

from django.conf import settings
from django.core.management import call_command
from django.utils import timezone

from simple_messaging.models import OutgoingMessage
from simple_messaging_dialog_support.models import DialogAlert

from .models import Participant

def fetch_destination(identifier):
    matched = Participant.objects.filter(identifier=identifier).first()

    if matched is not None:
        return matched.fetch_destination()

    return None

def encrypt_addresses():
    for participant in Participant.objects.all():
        participant.set_phone_number(participant.fetch_destination())

def disable_keywords_for_message(incoming_message):
    sender = incoming_message.current_sender()

    now = timezone.now()

    participant_found = False

    for participant in Participant.objects.all():
        if sender == participant.current_phone_number():
            participant_found = True

            start_date = participant.translate_to_localtime(participant.created).date()

            today = participant.translate_to_localtime(now).date()

            day_index = (today - start_date).days - participant.days_paused() - participant.days_overlapped()

            if day_index >= settings.PLAN_SAFE_TOTAL_PROGRAM_DAYS:
                return True

    if participant_found:
        return False

    return True

def preprocess_message(incoming_message):
    transmission_metadata = json.loads(incoming_message.transmission_metadata)

    channel = transmission_metadata.get('message_channel', None)

    if channel == 'trial-ops':
        sender = incoming_message.current_sender()

        now = timezone.now()

        participant = None

        for test_participant in Participant.objects.filter(active=True):
            if test_participant.fetch_destination() == sender:
                participant = test_participant

        message = 'New Trial Ops message received from an unknown party.\n\nPlease login to the dashboard to review the issue in the message log.'

        if participant is not None:
            message = 'New Trial Ops message received from %s.\n\nPlease login to the dashboard to review the issue in the messaging console for this participant.' % participant.identifier

        alert = DialogAlert.objects.create(sender=incoming_message.current_sender(), dialog=None, message=message, added=now, last_updated=now)
        alert.encrypt_sender()

        for app in settings.INSTALLED_APPS:
            try:
                app_dialog_api = importlib.import_module(app + '.dialog_api')

                app_dialog_api.handle_dialog_alert(alert)
            except ImportError:
                pass
            except AttributeError:
                pass

        return True

    return False


def process_incoming_message(incoming_message):
    transmission_metadata = json.loads(incoming_message.transmission_metadata)

    channel = transmission_metadata.get('message_channel', None)

    if channel == 'trial-ops':
        return

    if disable_keywords_for_message(incoming_message):
        now = timezone.now()

        message = settings.PLAN_SAFE_UNMONITORED_MESSAGE

        outgoing = OutgoingMessage.objects.create(destination=incoming_message.current_sender(), send_date=now, message=message)
        outgoing.encrypt_destination()

        call_command('simple_messaging_send_pending_messages')

    # Wire up "end program" / "resume program" function to set user as inactive
