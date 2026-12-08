# pylint: disable=no-member, line-too-long, too-many-lines, unsupported-assignment-operation

import datetime
import random

from urllib.parse import urlparse

try:
    from collections import UserDict
except ImportError:
    from UserDict import UserDict

import phonenumbers
import pytz
import requests

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import models
from django.db.models.signals import pre_save, post_save, m2m_changed
from django.dispatch import receiver
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import get_random_string

from django_dialog_engine.models import DialogScript
from simple_messaging.models import encrypt_value, decrypt_value, OutgoingMessage
from simple_messaging_dialog_support.models import DialogSession

SUPPORTER_ROLES = (
    ('distraction', 'Distraction',),
    ('help', 'Help',),
    ('medical', 'Medical Provider',),
    ('mental-health', 'Mental Heath Provider',),
    ('provider', 'Provider',),
)


class TimeZone(models.Model):
    name = models.CharField(max_length=1048576, unique=True)
    country_code = models.CharField(max_length=1048576)
    friendly_name = models.CharField(max_length=1048576, unique=True, null=True, blank=True)
    order = models.IntegerField(default=0)

    def __str__(self): # pylint: disable=invalid-str-returned
        return self.name

class StudyArm(models.Model):
    name = models.CharField(max_length=1048576, unique=True)
    identifier = models.CharField(max_length=1048576)

    def __str__(self): # pylint: disable=invalid-str-returned
        return self.name

class CrisisHelpLine(models.Model):
    name = models.CharField(max_length=1024)
    voice_url = models.CharField(max_length=1024, null=True, blank=True)
    voice_label = models.CharField(max_length=1024, null=True, blank=True)
    messaging_url = models.CharField(max_length=1024, null=True, blank=True)
    messaging_label = models.CharField(max_length=1024, null=True, blank=True)
    website = models.URLField(max_length=2048, null=True, blank=True)

    order_label = models.IntegerField(default=0)

    blurb = models.TextField(null=True, blank=True)

    is_warmline = models.BooleanField(default=False)

    def __str__(self):
        return str(self.name)

    def contact_url(self):
        if self.voice_url is not None:
            return self.voice_url

        if self.messaging_url is not None:
            return self.messaging_url

        if self.website is not None:
            return self.website

        return ''

class ParticipantManager(models.Manager):
    def generate_identifier(self, prefix='', digits=12):
        identifier = None

        while identifier is None:
            numeric = '%s' % random.randint(0, (10 ** digits) - 1) # nosec

            while len(numeric) < digits:
                numeric = '0' + numeric

            identifier = '%s%s' % (prefix, numeric)

            if Participant.objects.filter(identifier=identifier).count() > 0:
                identifier = None

        return identifier

    def create_participant(self, phone_number, personalized_name, time_zone, study_arm, start_time, end_time, identifier=None, metadata=dict): # pylint: disable=too-many-arguments
        parsed = phonenumbers.parse(phone_number, settings.PHONE_REGION)

        phone_number = phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)

        return Participant.objects.create(identifier=identifier, phone_number=phone_number, time_zone=TimeZone.objects.get(name=time_zone), study_arm=StudyArm.objects.get(identifier=study_arm), day_start=start_time, day_end=end_time, personalized_name=personalized_name, metadata=metadata)

class Participant(models.Model):
    objects = ParticipantManager()

    identifier = models.CharField(max_length=4096, null=True, blank=True)
    phone_number = models.CharField(max_length=4096, null=True, blank=True)
    personalized_name = models.CharField(max_length=4096, null=True, blank=True)

    time_zone = models.ForeignKey(TimeZone, null=True, blank=True, related_name='participants', on_delete=models.SET_NULL)

    day_start = models.TimeField(default=datetime.time(8, 0))
    day_end = models.TimeField(default=datetime.time(20, 0))

    study_arm = models.ForeignKey(StudyArm, null=True, blank=True, related_name='participants', on_delete=models.SET_NULL)

    active = models.BooleanField(default=True)

    metadata = models.JSONField(default=dict, blank=True)

    created = models.DateTimeField(default=timezone.now)
    updated = models.DateTimeField(default=timezone.now)

    login_token = models.CharField(max_length=1024, null=True, blank=True)

    def current_phone_number(self):
        if self.phone_number is not None and self.phone_number.startswith('secret:'):
            return decrypt_value(self.phone_number)

        return self.phone_number

    def fetch_today_start(self):
        now = self.translate_to_localtime(timezone.now())

        return now.replace(hour=self.day_start.hour, minute=self.day_start.minute, second=0, microsecond=0)

    def obfuscated_phone_number(self):
        return self.fetch_destination(obfuscated=True)

    def fetch_destination(self, obfuscated=False):
        phone_number = self.phone_number

        if self.phone_number is not None and self.phone_number.startswith('secret:'):
            phone_number = decrypt_value(self.phone_number)

        if obfuscated:
            phone_number = 'XXX-XXX-%s' % phone_number[-4:]

        return phone_number

    def set_phone_number(self, phone_number):
        if self.time_zone is None:
            self.time_zone = TimeZone.objects.all().first()

        if phone_number is None:
            self.phone_number = None

            return

        parsed_number = phonenumbers.parse(phone_number, self.time_zone.country_code)

        formatted_number = phonenumbers.format_number(parsed_number, phonenumbers.PhoneNumberFormat.E164)

        self.phone_number = encrypt_value(formatted_number)

        self.save()

    def __str__(self): # pylint: disable=invalid-str-returned
        if self.identifier is not None:
            return self.identifier

        return str(self.fetch_destination(obfuscated=True))

    def translate_to_localtime(self, original):
        here_tz = pytz.timezone(settings.TIME_ZONE)

        try:
            here_tz = pytz.timezone(self.time_zone.name)
        except AttributeError:
            pass

        return original.astimezone(here_tz)

    def fetch_safety_plan(self):
        plan = self.safety_plans.order_by('-created').first()

        if plan is None:
            now = timezone.now()

            plan = SafetyPlan.objects.create(participant=self, created=now, last_updated=now)

        return plan

    def get_absolute_url(self):
        if self.login_token is None or self.login_token == '':  # nosec
            self.login_token = get_random_string(length=32)
            self.save()

        return '%s%s' % (settings.SITE_URL, reverse('plan_safe_safety_plan', args=[self.login_token]))

    def days_overlapped(self):
        overlap_dates = self.metadata.get('overlap_dates', [])

        today = self.fetch_today_start().date()

        overlap_count = 0

        for date_str in overlap_dates:
            when_date = datetime.datetime.strptime(date_str, '%Y-%m-%d').date()

            if when_date <= today:
                overlap_count += 1

        return overlap_count

    def is_overlapped(self):
        overlap_dates = self.metadata.get('overlap_dates', [])

        now = timezone.now()

        today = self.translate_to_localtime(now).date().isoformat()

        return (today in overlap_dates) # pylint: disable=superfluous-parens

    def has_open_dialog(self):
        if self.is_overlapped():
            return True

        now = self.translate_to_localtime(timezone.now())

        for session in DialogSession.objects.filter(finished=None):
            if session.current_destination() == self.current_phone_number():
                if session.dialog.key == 'wildcard-keyword-launcher':
                    return True

                session_start = self.translate_to_localtime(session.started)

                if now.date() != session_start.date():
                    overlap_dates = self.metadata.get('overlap_dates', [])

                    when_key = now.date().isoformat()

                    if (when_key in overlap_dates) is False:
                        overlap_dates.append(when_key)

                        self.metadata['overlap_dates'] = overlap_dates # pylint: disable=unsupported-assignment-operation

                        self.save()

                return True

        return False

    def days_paused(self):
        pause_dates = self.metadata.get('pause_dates', [])

        today = self.fetch_today_start().date()

        pause_count = 0

        for date_str in pause_dates:
            when_date = datetime.datetime.strptime(date_str, '%Y-%m-%d').date()

            if when_date <= today:
                pause_count += 1

        return pause_count

    def remaining_pause_days(self):
        return max(settings.PLAN_SAFE_MAX_PAUSE_DAYS - self.days_paused(), 0)

    def is_paused(self):
        pause_dates = self.metadata.get('pause_dates', [])

        now = timezone.now()

        today = self.translate_to_localtime(now).date().isoformat()

        return (today in pause_dates) # pylint: disable=superfluous-parens

    def fetch_dialogs(self, seen=True):
        seen_dialogs = []

        for message in  OutgoingMessage.objects.messages_to_destination(self.fetch_destination(), include_unsent=(seen is False), since=self.created, message__startswith='dialog:'):
            script_id = message.message.replace('dialog:', '')

            script = DialogScript.objects.filter(identifier=script_id).first()

            if script is not None:
                seen_dialogs.append({
                    'identifier': script.identifier,
                    'labels': script.labels_list(),
                    'when': message.send_date,
                })

        return seen_dialogs

    def add_pause_dates(self, day_count):
        now = timezone.now()
        pause_date = self.translate_to_localtime(now).date()

        pause_dates = self.metadata.get('pause_dates', [])

        while day_count > 0:
            pause_date = pause_date + datetime.timedelta(days=1)

            pause_str = pause_date.isoformat()

            if (pause_str in pause_dates) is False:
                pause_dates.append(pause_str)

            day_count -= 1

        self.metadata['pause_dates'] = pause_dates
        self.save()

    def cancel_pause(self):
        now = timezone.now()

        today = self.translate_to_localtime(now).date()
        tomorrow = today + datetime.timedelta(days=1)

        tomorrow_str = tomorrow.isoformat()

        pause_dates = self.metadata.get('pause_dates', [])

        to_remove = []

        for pause_day in pause_dates:
            if pause_day >= tomorrow_str:
                to_remove.append(pause_day)

        for remove_day in to_remove:
            while remove_day in pause_dates:
                pause_dates.remove(remove_day)

        self.metadata['pause_dates'] = pause_dates
        self.save()

    def local_time(self, when):
        here_tz = pytz.timezone(self.time_zone.name)

        if when.tzinfo is None:
            return here_tz.localize(when)

        return when.astimezone(here_tz)

class SafetyPlan(models.Model): # pylint: disable=too-many-public-methods, too-many-instance-attributes
    participant = models.ForeignKey(Participant, null=True, blank=True, related_name='safety_plans', on_delete=models.SET_NULL)

    created = models.DateTimeField(default=timezone.now)
    last_updated = models.DateTimeField(default=timezone.now)

    warning_signs = models.TextField(max_length=1048576, null=True, blank=True,)
    coping_skills = models.TextField(max_length=1048576, null=True, blank=True,)
    environmental_safety = models.TextField(max_length=1048576, null=True, blank=True,)

    crisis_help_lines = models.ManyToManyField(CrisisHelpLine, related_name='safety_plans')

    people_distraction = models.TextField(max_length=1048576, null=True, blank=True,)
    message_distraction = models.TextField(max_length=8192, null=True, blank=True,)

    people_help = models.TextField(max_length=1048576, null=True, blank=True,)
    message_help = models.TextField(max_length=8192, null=True, blank=True,)

    people_medical_provider = models.TextField(max_length=1048576, null=True, blank=True,)
    message_medical_provider = models.TextField(max_length=8192, null=True, blank=True,)

    people_mental_health_provider = models.TextField(max_length=1048576, null=True, blank=True,)
    message_mental_health_provider = models.TextField(max_length=8192, null=True, blank=True,)

    people_provider = models.TextField(max_length=1048576, null=True, blank=True,)

    metadata = models.JSONField(default=dict, blank=True)

    def __str__(self):
        return 'Safety plan for %s' % self.participant

    def fetch_list(self, list_obj): # pylint: disable=no-self-use
        to_return = []

        if list_obj is None:
            return to_return

        lower_items = []

        for item in list_obj.splitlines():
            if len(item.strip()) > 0:
                if (item.strip().lower() in lower_items) is False:
                    to_return.append(item.strip())
                    lower_items.append(item.strip().lower())

        return to_return

    def add_to_list(self, updated_list, new_items): # pylint: disable=no-self-use
        to_add = []

        for new_item in new_items:
            to_add.append(str(new_item).strip())

        for item in updated_list:
            for new_item in new_items:
                if isinstance(item, UserDict):
                    item_name = item.get('value', '')

                    if str(item_name).strip().lower() == str(new_item).lower():
                        to_add.remove(str(new_item))

                        break

                elif str(item).strip().lower() == str(new_item).lower():
                    if new_item in to_add:
                        to_add.remove(new_item)

                    break

        updated_list.extend(to_add)

        return updated_list

    def remove_from_list(self, updated_list, to_remove): # pylint: disable=no-self-use
        new_list = updated_list.copy()

        for remove_item in to_remove:
            for item in updated_list:
                if isinstance(item, (UserDict, dict)):
                    item_name = item.get('value', item.get('name', ''))

                    if str(item_name).strip().lower() == str(remove_item).lower():
                        while item in new_list:
                            new_list.remove(item)

                elif str(item).strip().lower() == str(remove_item).strip().lower():
                    while item in new_list:
                        new_list.remove(item)

        return new_list

    def fetch_coping_skills(self):
        return self.fetch_list(self.coping_skills)

    def add_coping_skills(self, coping_skills):
        updated_list = self.add_to_list(self.fetch_coping_skills(), coping_skills)

        self.coping_skills = '\n'.join(updated_list)
        self.save()

    def remove_coping_skills(self, coping_skills):
        updated_list = self.remove_from_list(self.fetch_coping_skills(), coping_skills)

        self.coping_skills = '\n'.join(updated_list)
        self.save()

    def reset_coping_skills(self):
        self.coping_skills = None
        self.save()

    def fetch_warning_signs(self):
        return self.fetch_list(self.warning_signs)

    def add_warning_signs(self, warning_signs):
        updated_list = self.add_to_list(self.fetch_warning_signs(), warning_signs)

        self.warning_signs = '\n'.join(updated_list)
        self.save()

    def remove_warning_signs(self, warning_signs):
        updated_list = self.remove_from_list(self.fetch_warning_signs(), warning_signs)

        self.warning_signs = '\n'.join(updated_list)
        self.save()

    def reset_warning_signs(self):
        self.warning_signs = None
        self.save()

    def fetch_people_distraction(self):
        people = self.fetch_list(self.people_distraction)

        people_list = []

        for person_str in people:
            tokens = person_str.split(';')

            person = {
                'name': tokens[0].strip()
            }

            if len(tokens) > 1:
                person['message'] = tokens[1].strip()

            people_list.append(person)

        return people_list

    def add_people_distractions(self, people_distractions):
        updated_list = self.add_to_list(self.fetch_people_distraction(), people_distractions)

        new_list = []

        for item in updated_list:
            if isinstance(item, str):
                new_list.append(item)
            else:
                name = item.get('name', None)
                message = item.get('message', None)

                if message is not None:
                    new_list.append('%s; %s' % (name, message))
                else:
                    new_list.append(name)

        self.people_distraction = '\n'.join(new_list)
        self.save()

    def remove_people_distractions(self, people_distractions):
        updated_list = self.remove_from_list(self.fetch_people_distraction(), people_distractions)

        new_list = []

        for item in updated_list:
            if isinstance(item, str):
                new_list.append(item)
            else:
                name = item.get('name', None)
                message = item.get('message', None)

                if message is not None:
                    new_list.append('%s; %s' % (name, message))
                else:
                    new_list.append(name)

        self.people_distraction = '\n'.join(new_list)
        self.save()

    def reset_people_distractions(self):
        self.people_distraction = None
        self.save()

    def update_people_distraction_message(self, person, message): # pylint: disable=invalid-name, too-many-branches
        person = person.strip()
        message = message.strip()

        if (person is not None) and (('\n' in person) or ('\r' in person)):
            person = None

        if person in ('', None):
            if self.message_distraction in ('', None):
                self.message_distraction = message
            else:
                self.message_distraction = '%s\n\n%s' % (self.message_distraction, message)
        else:
            people = []

            if self.people_distraction is not None and self.people_distraction.strip() != '':
                people = self.people_distraction.splitlines()

            new_people = []

            updated = False

            for list_person in people:
                tokens = list_person.split(';')

                if tokens[0].lower() == person.lower():
                    if message == '':
                        new_people.append(tokens[0])
                    else:
                        new_people.append('%s; %s' % (tokens[0], message))

                    updated = True
                else:
                    new_people.append(list_person)

            if updated is False:
                if message == '':
                    new_people.append(person)
                else:
                    new_people.append('%s; %s' % (person, message))

            self.people_distraction = '\n'.join(new_people)

        self.save()

    def fetch_default_people_distraction_message(self): # pylint: disable=invalid-name
        return self.message_distraction

    def fetch_people_help(self):
        people = self.fetch_list(self.people_help)

        people_list = []

        for person_str in people:
            tokens = person_str.split(';')

            person = {
                'name': tokens[0].strip()
            }

            if len(tokens) > 1:
                person['message'] = tokens[1].strip()

            people_list.append(person)

        return people_list

    def add_people_helps(self, people_helps):
        updated_list = self.add_to_list(self.fetch_people_help(), people_helps)

        new_list = []

        for item in updated_list:
            if isinstance(item, str):
                new_list.append(item)
            else:
                name = item.get('name', None)
                message = item.get('message', None)

                if message is not None:
                    new_list.append('%s; %s' % (name, message))
                else:
                    new_list.append(name)

        self.people_help = '\n'.join(new_list)
        self.save()

    def remove_people_helps(self, people_helps):
        updated_list = self.remove_from_list(self.fetch_people_help(), people_helps)

        new_list = []

        for item in updated_list:
            if isinstance(item, str):
                new_list.append(item)
            else:
                name = item.get('name', None)
                message = item.get('message', None)

                if message is not None:
                    new_list.append('%s; %s' % (name, message))
                else:
                    new_list.append(name)

        self.people_help = '\n'.join(new_list)
        self.save()

    def reset_people_help(self):
        self.people_help = None
        self.save()

    def update_people_help_message(self, person, message): # pylint: disable=too-many-branches
        person = person.strip()
        message = message.strip()

        if (person is not None) and (('\n' in person) or ('\r' in person)):
            person = None

        if person in ('', None):
            if self.message_help in ('', None):
                self.message_help = message
            else:
                self.message_help = '%s\n\n%s' % (self.message_help, message)
        else:
            people = []

            if self.people_help is not None and self.people_help.strip() != '':
                people = self.people_help.splitlines()

            new_people = []

            updated = False

            for list_person in people:
                tokens = list_person.split(';')

                if tokens[0].lower() == person.lower():
                    if message == '':
                        new_people.append(tokens[0])
                    else:
                        new_people.append('%s; %s' % (tokens[0], message))

                    updated = True
                else:
                    new_people.append(list_person)

            if updated is False:
                if message == '':
                    new_people.append(person)
                else:
                    new_people.append('%s; %s' % (person, message))

            self.people_help = '\n'.join(new_people)

        self.save()

    def fetch_default_people_help_message(self): # pylint: disable=invalid-name
        return self.message_help

    def fetch_people_medical_provider(self):
        people = self.fetch_list(self.people_medical_provider)

        people_list = []

        for person_str in people:
            tokens = person_str.split(';')

            person = {
                'name': tokens[0].strip()
            }

            if len(tokens) > 1:
                person['message'] = tokens[1].strip()

            people_list.append(person)

        return people_list

    def add_people_medical_providers(self, people_medical_providers):
        updated_list = self.add_to_list(self.fetch_people_medical_provider(), people_medical_providers)

        new_list = []

        for item in updated_list:
            if isinstance(item, str):
                new_list.append(item)
            else:
                name = item.get('name', None)
                message = item.get('message', None)

                if message is not None:
                    new_list.append('%s; %s' % (name, message))
                else:
                    new_list.append(name)

        self.people_medical_provider = '\n'.join(new_list)
        self.save()

    def remove_people_medical_providers(self, people_medical_providers):
        updated_list = self.remove_from_list(self.fetch_people_medical_provider(), people_medical_providers)

        new_list = []

        for item in updated_list:
            if isinstance(item, str):
                new_list.append(item)
            else:
                name = item.get('name', None)
                message = item.get('message', None)

                if message is not None:
                    new_list.append('%s; %s' % (name, message))
                else:
                    new_list.append(name)

        self.people_medical_provider = '\n'.join(new_list)
        self.save()

    def reset_people_medical_provider(self):
        self.people_medical_provider = None
        self.save()

    def update_people_medical_message(self, person, message): # pylint: disable=too-many-branches
        person = person.strip()
        message = message.strip()

        if (person is not None) and (('\n' in person) or ('\r' in person)):
            person = None

        if person in ('', None):
            if self.message_medical_provider in ('', None):
                self.message_medical_provider = message
            else:
                self.message_medical_provider = '%s\n\n%s' % (self.message_medical_provider, message)
        else:
            people = []

            if self.people_medical_provider is not None and self.people_medical_provider.strip() != '':
                people = self.people_medical_provider.splitlines()

            new_people = []

            updated = False

            for list_person in people:
                tokens = list_person.split(';')

                if tokens[0].lower() == person.lower():
                    if message == '':
                        new_people.append(tokens[0])
                    else:
                        new_people.append('%s; %s' % (tokens[0], message))

                    updated = True
                else:
                    new_people.append(list_person)

            if updated is False:
                if message == '':
                    new_people.append(person)
                else:
                    new_people.append('%s; %s' % (person, message))

            self.people_medical_provider = '\n'.join(new_people)

        self.save()

    def fetch_default_people_medical_message(self): # pylint: disable=invalid-name
        return self.message_medical_provider

    def fetch_people_mental_health_provider(self): # pylint: disable=invalid-name
        people = self.fetch_list(self.people_mental_health_provider)

        people_list = []

        for person_str in people:
            tokens = person_str.split(';')

            person = {
                'name': tokens[0].strip()
            }

            if len(tokens) > 1:
                person['message'] = tokens[1].strip()

            people_list.append(person)

        return people_list

    def add_people_mental_health_providers(self, people_mental_health_providers): # pylint: disable=invalid-name
        updated_list = self.add_to_list(self.fetch_people_mental_health_provider(), people_mental_health_providers)

        new_list = []

        for item in updated_list:
            if isinstance(item, str):
                new_list.append(item)
            else:
                name = item.get('name', None)
                message = item.get('message', None)

                if message is not None:
                    new_list.append('%s; %s' % (name, message))
                else:
                    new_list.append(name)

        self.people_mental_health_provider = '\n'.join(new_list)
        self.save()

    def remove_people_mental_health_providers(self, people_mental_health_providers): # pylint: disable=invalid-name
        updated_list = self.remove_from_list(self.fetch_people_mental_health_provider(), people_mental_health_providers)

        new_list = []

        for item in updated_list:
            if isinstance(item, str):
                new_list.append(item)
            else:
                name = item.get('name', None)
                message = item.get('message', None)

                if message is not None:
                    new_list.append('%s; %s' % (name, message))
                else:
                    new_list.append(name)

        self.people_mental_health_provider = '\n'.join(new_list)
        self.save()

    def reset_people_mental_health_provider(self): # pylint: disable=invalid-name
        self.people_mental_health_provider = None
        self.save()

    def update_people_mental_health_message(self, person, message): # pylint: disable=invalid-name, too-many-branches
        person = person.strip()
        message = message.strip()

        if (person is not None) and (('\n' in person) or ('\r' in person)):
            person = None

        if person in ('', None):
            if self.message_mental_health_provider in ('', None):
                self.message_mental_health_provider = message
            else:
                self.message_mental_health_provider = '%s\n\n%s' % (self.message_mental_health_provider, message)
        else:
            people = []

            if self.people_mental_health_provider is not None and self.people_mental_health_provider.strip() != '':
                people = self.people_mental_health_provider.splitlines()

            new_people = []

            updated = False

            for list_person in people:
                tokens = list_person.split(';')

                if tokens[0].lower() == person.lower():
                    if message == '':
                        new_people.append(tokens[0])
                    else:
                        new_people.append('%s; %s' % (tokens[0], message))

                    updated = True
                else:
                    new_people.append(list_person)

            if updated is False:
                if message == '':
                    new_people.append(person)
                else:
                    new_people.append('%s; %s' % (person, message))

            self.people_mental_health_provider = '\n'.join(new_people)

        self.save()

    def add_helper_message(self, helper_type, helper_name, helper_message):
        if helper_type == 'distraction':
            self.update_people_distraction_message(helper_name, helper_message)
        elif helper_type == 'help':
            self.update_people_help_message(helper_name, helper_message)
        elif helper_type == 'medical':
            self.update_people_medical_message(helper_name, helper_message)
        elif helper_type == 'mental':
            self.update_people_mental_health_message(helper_name, helper_message)

    def fetch_default_people_mental_health_message(self): # pylint: disable=invalid-name
        return self.message_mental_health_provider

    def fetch_environmental_safety(self):
        return self.fetch_list(self.environmental_safety)

    def add_environmental_safeties(self, environmental_safeties):
        updated_list = self.add_to_list(self.fetch_environmental_safety(), environmental_safeties)

        self.environmental_safety = '\n'.join(updated_list)
        self.save()

    def remove_environmental_safeties(self, environmental_safeties):
        updated_list = self.remove_from_list(self.fetch_environmental_safety(), environmental_safeties)

        self.environmental_safety = '\n'.join(updated_list)
        self.save()

    def reset_environmental_safety(self):
        self.environmental_safety = None
        self.save()

    def fetch_reason_for_living(self, sample_count=None, avoid_repeats=False, sequential=True, skip_update=True): # pylint: disable=too-many-branches
        seen_reasons = self.metadata.get('seen_reasons_for_living', [])

        reasons = []
        unseen = []

        for reason in self.reason_for_living.all().order_by('created'):
            reasons.append(reason)

            if (reason.pk in seen_reasons) is False:
                unseen.append(reason)

        if sample_count is None:
            sample_count = len(reasons)

        if len(unseen) == 0:
            unseen = reasons

        seen = [item for item in reasons if item not in unseen]

        if avoid_repeats:
            if len(reasons) >= sample_count:
                if sequential is False:
                    sampled = random.sample(seen, k=(sample_count - len(unseen))) # pylint: disable=superfluous-parens # nosec
                else:
                    sampled = seen[:(sample_count - len(unseen))]

                unseen.extend(sampled)
            else:
                unseen = reasons
        elif sequential is False:
            unseen = random.sample(reasons, k=sample_count) # nosec

        if sequential is False:
            random.shuffle(unseen)

        for reason in unseen:
            seen_reasons.append(reason.pk)

        if len(seen_reasons) >= len(reasons):
            seen_reasons = []

        if skip_update is False:
            self.metadata['seen_reasons_for_living'] = seen_reasons # pylint: disable=unsupported-assignment-operation
            self.save()

        return unseen

    def add_reasons_for_living(self, reasons_for_living):
        for reason in reasons_for_living: # pylint: disable=too-many-nested-blocks
            reason_text = str(reason).strip()

            if reason_text == '' or self.reason_for_living.filter(caption__iexact=reason_text.lower()).count() == 0:
                reason_obj = ReasonForLiving.objects.create(safety_plan=self, created=timezone.now(), caption=reason_text.strip())

                if isinstance(reason, UserDict):
                    for media_item in reason.get('media', []):
                        media_type = media_item.get('type', '')

                        if media_type.startswith('image/'):
                            image_url = media_item.get('url', None)

                            if image_url is not None:
                                image_response = requests.get(image_url, timeout=300)

                                parsed = urlparse(image_url)

                                filename = parsed.path.split('/')[-1]

                                reason_obj.image.save(filename, ContentFile(image_response.content))

                                reason_obj.save()

                                break

    def add_reasons_for_living_from_url(self, caption=None, media_url=None):
        if caption is None:
            caption = ''

        reason_text = str(caption).strip()

        if caption == '' and media_url is not None:
            reason_obj = ReasonForLiving.objects.create(safety_plan=self, created=timezone.now(), caption=caption)
        else:
            reason_obj = self.reason_for_living.filter(caption__iexact=reason_text).first()

        if reason_obj is None:
            reason_obj = ReasonForLiving.objects.create(safety_plan=self, created=timezone.now(), caption=reason_text)

        if (media_url in (None, '')) is False:
            media_response = requests.get(media_url, timeout=300)

            media_type = media_response.headers.get('Content-Type', 'application/octet-stream')

            if media_type.startswith('image/'):
                parsed = urlparse(media_url)

                filename = parsed.path.split('/')[-1]

                reason_obj.image.save(filename, ContentFile(media_response.content))

                reason_obj.save()

    def remove_reasons_for_living(self, reasons_for_living):
        for reason in reasons_for_living:
            self.reason_for_living.filter(caption__iequals=reason.strip().lower()).delete()

    def reset_reason_for_living(self):
        self.reason_for_living.all().delete()

    def fetch_crisis_help_lines(self):
        help_lines = []

        for help_line in self.crisis_help_lines.all():
            help_lines.append(help_line)

        return help_lines

    def add_crisis_help_lines(self, crisis_help_lines):
        line_labels = []

        for help_line in crisis_help_lines: # pylint: disable=too-many-nested-blocks
            tokens = str(help_line).split()

            for token in tokens:
                if (token in line_labels) is False:
                    line_labels.append(token)

            for line_label in line_labels:
                try:
                    existing_line = CrisisHelpLine.objects.filter(order_label=int(line_label)).first()

                    if existing_line is not None:
                        self.crisis_help_lines.add(existing_line)
                    else:
                        for char_label in line_label: # Note - only works on single digits. Need more sophisticated for more digits.
                            try:
                                existing_line = CrisisHelpLine.objects.filter(order_label=int(char_label)).first()

                                if existing_line is not None:
                                    self.crisis_help_lines.add(existing_line)
                            except ValueError:
                                pass # Not found
                except ValueError:
                    pass # Not found

        self.save()

    def remove_crisis_help_lines(self, crisis_help_lines):
        line_labels = []

        for help_line in crisis_help_lines:
            tokens = help_line.split()

            for token in tokens:
                if (token in line_labels) is False:
                    line_labels.append(token)

            for line_label in line_labels:
                try:
                    existing_line = CrisisHelpLine.objects.filter(order_label=int(line_label)).first()

                    if existing_line is not None:
                        self.crisis_help_lines.remove(existing_line)
                except ValueError:
                    pass # Not found

        self.save()

    def reset_crisis_help_line(self):
        self.crisis_help_lines.clear()

    def pause_status(self):
        if self.is_paused():
            return 'Paused'

        return 'Not paused - %s day(s) remaining' % self.participant.remaining_pause_days()

    def is_paused(self):
        return self.participant.is_paused()

    def pause_dates(self, include_future=False):
        now = timezone.now()

        today = self.participant.translate_to_localtime(now).date().isoformat()

        to_return = []

        for date_str in self.participant.metadata.get('pause_dates', []):
            if date_str < today:
                to_return.append(date_str)
            elif date_str == today:
                to_return.append(date_str)
            elif include_future:
                to_return.append(date_str)

        return to_return

@receiver(pre_save, sender=SafetyPlan)
def pre_save_user(sender, instance, **kwargs): # pylint: disable=unused-argument
    instance.last_updated = timezone.now()

@receiver(post_save, sender=SafetyPlan)
def post_save_safety_plan_version(sender, instance, **kwargs): # pylint: disable=unused-argument
    new_version = SafetyPlanVersion(safety_plan=instance, version_created=timezone.now())

    new_version.participant = instance.participant
    new_version.created = instance.created
    new_version.last_updated = instance.last_updated

    new_version.warning_signs = instance.warning_signs
    new_version.coping_skills = instance.coping_skills
    new_version.environmental_safety = instance.environmental_safety

    new_version.people_distraction = instance.people_distraction
    new_version.message_distraction = instance.message_distraction

    new_version.people_help = instance.people_help
    new_version.message_help = instance.message_help

    new_version.people_medical_provider = instance.people_medical_provider
    new_version.message_medical_provider = instance.message_medical_provider

    new_version.people_mental_health_provider = instance.people_mental_health_provider
    new_version.message_mental_health_provider = instance.message_mental_health_provider

    new_version.people_provider = instance.people_provider

    new_version.metadata = instance.metadata

    new_version.save()

    for crisis_help_line in instance.crisis_help_lines.all():
        new_version.crisis_help_lines.add(crisis_help_line)

@receiver(m2m_changed, sender=SafetyPlan.crisis_help_lines.through)
def post_save_safety_plan_version_crisis_lines(sender, instance, action, pk_set, **kwargs): # pylint: disable=invalid-name, unused-argument
    if action in ('post_add', 'post_remove', 'post_clear',):
        post_save_safety_plan_version(sender=sender, instance=instance)

class SafetyPlanVersion(models.Model): # pylint: disable=too-many-public-methods, too-many-instance-attributes
    safety_plan = models.ForeignKey(SafetyPlan, null=True, blank=True, related_name='versions', on_delete=models.SET_NULL)
    version_created = models.DateTimeField()

    participant = models.ForeignKey(Participant, null=True, blank=True, related_name='safety_plan_versions', on_delete=models.SET_NULL)

    created = models.DateTimeField(default=timezone.now)
    last_updated = models.DateTimeField(default=timezone.now)

    warning_signs = models.TextField(max_length=1048576, null=True, blank=True,)
    coping_skills = models.TextField(max_length=1048576, null=True, blank=True,)
    environmental_safety = models.TextField(max_length=1048576, null=True, blank=True,)

    crisis_help_lines = models.ManyToManyField(CrisisHelpLine, related_name='safety_plans_versions')

    people_distraction = models.TextField(max_length=1048576, null=True, blank=True,)
    message_distraction = models.TextField(max_length=8192, null=True, blank=True,)

    people_help = models.TextField(max_length=1048576, null=True, blank=True,)
    message_help = models.TextField(max_length=8192, null=True, blank=True,)

    people_medical_provider = models.TextField(max_length=1048576, null=True, blank=True,)
    message_medical_provider = models.TextField(max_length=8192, null=True, blank=True,)

    people_mental_health_provider = models.TextField(max_length=1048576, null=True, blank=True,)
    message_mental_health_provider = models.TextField(max_length=8192, null=True, blank=True,)

    people_provider = models.TextField(max_length=1048576, null=True, blank=True,)

    metadata = models.JSONField(default=dict, blank=True)

    def __str__(self):
        return '%s (%s)' % (self.safety_plan, self.version_created)

class Supporter(models.Model):
    safety_plan = models.ForeignKey(SafetyPlan, related_name='supporters', null=True, blank=True, on_delete=models.SET_NULL)

    created = models.DateTimeField(default=timezone.now)

    name = models.CharField(max_length=2048, null=True, blank=True)
    contact = models.CharField(max_length=2048, null=True, blank=True)
    role = models.CharField(max_length=2048, choices=SUPPORTER_ROLES)
    message = models.TextField(max_length=1048576, null=True, blank=True)

class ReasonForLiving(models.Model):
    safety_plan = models.ForeignKey(SafetyPlan, related_name='reason_for_living', null=True, blank=True, on_delete=models.SET_NULL)

    created = models.DateTimeField(default=timezone.now)

    caption = models.TextField(max_length=1048576, null=True, blank=True,)
    image = models.ImageField(upload_to='plan_safe/reasons_images', null=True, blank=True)

    def __str__(self):
        return str(self.caption)
