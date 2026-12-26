import base64
import logging
import os
import re
import smtplib
import socket
import ssl
from collections import namedtuple
from email import charset, encoders
from email.mime.base import MIMEBase
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, parseaddr

from flask import current_app, has_app_context

from app import runner
from app.database import db
from app.models.portal import SiteSettings
from app.utils.decorators import async_task


logger = logging.getLogger(__name__)

STARTTLS_MODES = ('never', 'auto', 'required')
DEFAULT_STARTTLS = 'never'
DEFAULT_TIMEOUT = 15
MAIL_JOB = 'mail.send'
RETRY_WAITS = (60, 300, 1500, 7500, 37500)

Outcome = namedtuple('Outcome', 'ok sent retry refused code')

_CONFIG_KEYS = {
    'smtp_server': 'SCALARGIS_SMTP_SERVER',
    'smtp_port': 'SCALARGIS_SMTP_PORT',
    'use_ssl_email': 'SCALARGIS_USE_SSL_EMAIL',
    'smtp_username': 'SCALARGIS_SMTP_USERNAME',
    'smtp_password': 'SCALARGIS_SMTP_PASSWORD',
    'sender_username': 'SCALARGIS_SENDER_USERNAME',
    'sender_email': 'SCALARGIS_SENDER_EMAIL',
}

_DB_KEYS = ('smtp_server', 'smtp_port', 'use_ssl_email', 'smtp_username', 'smtp_password')


def _parse_bool(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in ('true', '1', 'yes', 'on'):
        return True
    if text in ('false', '0', 'no', 'off'):
        return False
    return None


def get_mail_settings():
    """Return SMTP settings from the Flask config, overridden by site_settings rows."""
    site_settings = {}
    config = current_app.config

    for key, config_key in _CONFIG_KEYS.items():
        if config_key in config:
            site_settings[key] = config[config_key]

    for r in db.session.query(SiteSettings).all():
        code = (r.code or '').lower()
        if code not in _DB_KEYS or not r.setting_value:
            continue
        if code == 'use_ssl_email':
            parsed = _parse_bool(r.setting_value)
            if parsed is not None:
                site_settings[code] = parsed
        else:
            site_settings[code] = r.setting_value

    return site_settings


def _resolve_starttls(settings):
    config = current_app.config
    if 'SCALARGIS_SMTP_STARTTLS' in config:
        mode = str(config['SCALARGIS_SMTP_STARTTLS'] or '').strip().lower()
        return mode if mode in STARTTLS_MODES else None
    if _parse_bool(settings.get('use_ssl_email')):
        return 'required'
    return DEFAULT_STARTTLS


def _resolve_timeout():
    try:
        timeout = float(current_app.config.get('SCALARGIS_SMTP_TIMEOUT', DEFAULT_TIMEOUT))
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return timeout if timeout > 0 else DEFAULT_TIMEOUT


def _resolve_port(value):
    if value is None or value == '':
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _looks_like_email(value):
    if not value or not isinstance(value, str):
        return False
    local, _, domain = value.strip().rpartition('@')
    return bool(local) and '.' in domain and not domain.endswith('.')


def _resolve_sender(settings):
    display, address = parseaddr(settings.get('sender_email') or '')
    sender_username = (settings.get('sender_username') or '').strip()

    if not _looks_like_email(address) and _looks_like_email(sender_username):
        address = sender_username
    if not display and sender_username and '@' not in sender_username:
        display = sender_username

    if not _looks_like_email(address):
        return None, None
    return display or None, address


def get_connection_settings():
    """Return the resolved SMTP connection settings, or None when mail is not configured."""
    settings = get_mail_settings()

    server = settings.get('smtp_server')
    port = _resolve_port(settings.get('smtp_port'))
    if not server or not port:
        return None

    starttls = _resolve_starttls(settings)
    display, address = _resolve_sender(settings)

    return {
        'smtp_server': server,
        'smtp_port': port,
        'smtp_username': settings.get('smtp_username') or None,
        'smtp_password': settings.get('smtp_password') or '',
        'starttls': starttls,
        'tls_verify': _parse_bool(current_app.config.get('SCALARGIS_SMTP_TLS_VERIFY', True)) is not False,
        'timeout': _resolve_timeout(),
        'sender_display': display,
        'sender_email': address,
    }


def _text_part(body, subtype):
    cs = charset.Charset('utf-8')
    cs.body_encoding = charset.QP
    return MIMEText(body, subtype, cs)


def _content(item):
    """The bytes of an attachment or inline image, from its base64 data or else its file."""
    if item.get('data') is not None:
        return base64.b64decode(item['data'])
    with open(item['filepath'], 'rb') as fh:
        return fh.read()


def _packed_attachment(attachment):
    """An attachment with its bytes inside, which needs no file."""
    return {'filename': attachment.get('filename') or os.path.basename(attachment.get('filepath')),
            'data': base64.b64encode(_content(attachment)).decode('ascii')}


def _packed_image(image):
    """An inline image with its bytes inside, or None when its file is missing."""
    filepath = image.get('filepath')
    if not filepath or not os.path.isfile(filepath):
        logger.warning('Send mail: inline image missing on disk: cid=%s path=%s', image.get('cid'), filepath)
        return None
    return {'cid': image.get('cid'), 'filename': image.get('filename') or os.path.basename(filepath),
            'mimetype': image.get('mimetype'), 'data': base64.b64encode(_content(image)).decode('ascii')}


def _attach_inline_image(container, image):
    filepath = image.get('filepath')
    cid = image.get('cid')
    filename = image.get('filename') or (os.path.basename(filepath) if filepath else cid)
    mimetype = image.get('mimetype') or 'image/png'
    subtype = mimetype.split('/', 1)[1] if '/' in mimetype else 'png'

    if image.get('data') is None and (not filepath or not os.path.isfile(filepath)):
        logger.warning('Send mail: inline image missing on disk: cid=%s path=%s', cid, filepath)
        return

    part = MIMEImage(_content(image), _subtype=subtype)
    part.add_header('Content-ID', '<{}>'.format(cid))
    part.add_header('Content-Disposition', 'inline', filename=filename)
    container.attach(part)


def _attach_file(container, attachment):
    filename = attachment.get('filename') or os.path.basename(attachment.get('filepath'))

    part = MIMEBase('application', 'octet-stream')
    part.set_payload(_content(attachment))
    encoders.encode_base64(part)
    part.add_header('Content-Disposition', 'attachment', filename=filename)
    container.attach(part)


def build_message(*, subject, html_body, text_body=None, recipients, sender_email,
                  sender_display=None, inline_images=None, attachments=None):
    """Build the MIME tree: alternative text/html, wrapped in related when inline images exist."""
    alternative = MIMEMultipart('alternative')
    if text_body:
        alternative.attach(_text_part(text_body, 'plain'))
    if html_body or not text_body:
        alternative.attach(_text_part(html_body or '', 'html'))

    images = list(inline_images or [])
    if images:
        outer = MIMEMultipart('related')
        outer.attach(alternative)
        for image in images:
            _attach_inline_image(outer, image)
    else:
        outer = alternative

    outer['Subject'] = subject
    outer['From'] = formataddr((sender_display, sender_email)) if sender_display else sender_email
    outer['To'] = ', '.join(recipients)

    for attachment in attachments or []:
        _attach_file(outer, attachment)

    return outer


def _tls_context(verify):
    context = ssl.create_default_context()
    if not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _safe_reply(reply):
    """A server reply for a log line, with its URLs cut out, because a reply can quote the mail."""
    text = reply.decode('utf-8', 'replace') if isinstance(reply, bytes) else str(reply)
    return re.sub(r'(?i)(https?://|www\.)\S+', '<url>', text)


def _split_refused(refused):
    """(retry, refused, code) from the recipients that the server turned down, where a 5xx is final."""
    retry = [r for r, (code, _) in refused.items() if not 500 <= code < 600]
    final = [r for r, (code, _) in refused.items() if 500 <= code < 600]
    codes = [refused[r][0] for r in retry or final]
    return retry, final, codes[0] if codes else 0


def _log_refused(refused):
    for rcpt, (code, reason) in refused.items():
        logger.error('Send mail: recipient refused to=%s code=%s reason=%r', rcpt, code, _safe_reply(reason))


def attempt_delivery(message, recipients, conn):
    """Open one SMTP session and send. Return the Outcome: who got it, who to retry, and who is refused."""
    host = conn['smtp_server']
    port = conn['smtp_port']
    mode = conn['starttls']
    username = conn['smtp_username']
    taken, turned_down = [], {}
    code, final = 0, False

    try:
        with smtplib.SMTP(host, port, timeout=conn['timeout']) as smtp:
            smtp.ehlo()
            tls_active = False

            if mode in ('auto', 'required'):
                if smtp.has_extn('starttls'):
                    try:
                        smtp.starttls(context=_tls_context(conn['tls_verify']))
                        smtp.ehlo()
                    except Exception as e:
                        logger.error('Send mail: STARTTLS failed host=%s:%s mode=%s, send aborted: %s',
                                     host, port, mode, e)
                        return Outcome(False, [], list(recipients), [], 0)
                    tls_active = True
                elif mode == 'required':
                    logger.error('Send mail: STARTTLS required but not offered by host=%s:%s, send aborted',
                                 host, port)
                    return Outcome(False, [], list(recipients), [], 0)
                else:
                    logger.info('Send mail: no STARTTLS offered by host=%s:%s, sending plaintext', host, port)

            if username:
                if not tls_active:
                    logger.warning('Send mail: SMTP login as %r without TLS to host=%s:%s', username, host, port)
                smtp.login(username, conn['smtp_password'])

            turned_down = smtp.send_message(message, from_addr=conn['sender_email'], to_addrs=recipients) or {}

            _log_refused(turned_down)
            taken = [r for r in recipients if r not in turned_down]
            logger.info('Send mail: delivered host=%s:%s tls=%s subject=%r to=%s',
                        host, port, tls_active, message.get('Subject'), ', '.join(taken))

        return Outcome(True, taken, *_split_refused(turned_down))

    except smtplib.SMTPRecipientsRefused as e:
        turned_down = e.recipients or {}
        _log_refused(turned_down)
        _, final, code = _split_refused(turned_down)
        return Outcome(False, [], [r for r in recipients if r not in final], final, code)
    except smtplib.SMTPSenderRefused as e:
        code = e.smtp_code
        logger.error('Send mail: sender refused code=%s sender=%r: %r', e.smtp_code, e.sender,
                     _safe_reply(e.smtp_error))
    except smtplib.SMTPResponseException as e:
        code, final = e.smtp_code, isinstance(e, smtplib.SMTPDataError) and 500 <= e.smtp_code < 600
        logger.error('Send mail: server refused host=%s:%s code=%s: %r', host, port, e.smtp_code,
                     _safe_reply(e.smtp_error))
    except socket.timeout:
        logger.error('Send mail: timeout host=%s:%s', host, port)
    except (smtplib.SMTPException, OSError) as e:
        logger.error('Send mail: SMTP failure host=%s:%s: %s', host, port, _safe_reply(e))
    except Exception:
        final = True
        logger.exception('Send mail: unexpected failure host=%s:%s', host, port)

    if taken:
        return Outcome(False, taken, *_split_refused(turned_down))
    left = list(recipients)
    return Outcome(False, [], [] if final else left, left if final else [], code)


def deliver(message, recipients, conn):
    """Open one SMTP session and send the message. Return True when at least one recipient is accepted."""
    return attempt_delivery(message, recipients, conn).ok


class MailNotSent(Exception):
    """The mail job ends with no more tries."""


def _usable_settings():
    conn = get_connection_settings()
    if conn is None or conn['starttls'] is None or not conn['sender_email']:
        return None
    return conn


def _send_job(ctx):
    """Send the mail of a mail.send job with the settings of now, or raise RetryLater for who is left."""
    mail = ctx.payload
    pending = list(dict.fromkeys(mail.get('pending') or mail['recipients']))
    tries = mail.get('tries', 0) + 1
    try:
        conn = _usable_settings()
    except Exception as e:
        db.session.rollback()
        logger.error('Send mail: could not load settings: %s', e.__class__.__name__)
        conn = None

    if conn is None:
        outcome = Outcome(False, [], pending, [], 0)
        logger.error('Send mail: no usable SMTP settings in this process, subject=%r', mail['subject'])
    else:
        message = build_message(
            subject=mail['subject'], html_body=mail['html_body'], text_body=mail['text_body'],
            recipients=mail['recipients'], sender_email=conn['sender_email'], sender_display=conn['sender_display'],
            inline_images=mail['inline_images'], attachments=mail['attachments'])
        outcome = attempt_delivery(message, pending, conn)

    sent = mail.get('sent', 0) + len(outcome.sent)
    refused = mail.get('refused', 0) + len(outcome.refused)
    left = len(outcome.retry)
    if left:
        reason = 'try {0}: not sent to {1} of {2} recipients, SMTP code {3}'.format(
            tries, left, len(mail['recipients']), outcome.code or 'none')
        if tries <= len(RETRY_WAITS):
            wait = RETRY_WAITS[tries - 1]
            logger.warning('Send mail: next try in %s s, subject=%r, %s', wait, mail['subject'], reason)
            raise runner.RetryLater(wait, dict(mail, pending=outcome.retry, tries=tries, sent=sent,
                                               refused=refused), reason)
        logger.error('Send mail: gave up after %s tries, subject=%r to=%s', tries, mail['subject'],
                     ', '.join(outcome.retry))
        raise MailNotSent(reason)
    if not sent:
        raise MailNotSent('the server refused the mail, SMTP code {0}'.format(outcome.code or 'none'))
    return {'sent': sent, 'refused': refused}


runner.register_job_type(MAIL_JOB, _send_job, private=True)


@async_task
def _deliver_async(app, message, recipients, conn):
    with app.app_context():
        deliver(message, recipients, conn)


def _dispatch(app, *, subject, html_body, text_body, recipients, inline_images, attachments):
    if isinstance(recipients, str):
        recipients = [recipients]
    recipient_list = [r.strip() for r in (recipients or []) if r and r.strip()]
    if not recipient_list:
        logger.warning('Send mail: no recipients, subject=%r', subject)
        return False

    try:
        conn = get_connection_settings()
    except Exception as e:
        logger.error('Send mail: could not load settings: %s', e)
        return False

    if conn is None:
        logger.info('Send mail: SMTP not configured, skipped subject=%r', subject)
        return False
    if conn['starttls'] is None:
        logger.error('Send mail: invalid SCALARGIS_SMTP_STARTTLS %r, expected one of %s',
                     current_app.config.get('SCALARGIS_SMTP_STARTTLS'), ', '.join(STARTTLS_MODES))
        return False
    if not conn['sender_email']:
        logger.error('Send mail: no valid sender address, skipped subject=%r', subject)
        return False

    try:
        content = {
            'subject': str(subject),
            'html_body': None if html_body is None else str(html_body),
            'text_body': None if text_body is None else str(text_body),
            'recipients': recipient_list,
            'inline_images': [packed for packed in map(_packed_image, inline_images or []) if packed],
            'attachments': [_packed_attachment(attachment) for attachment in attachments or []],
        }
        message = build_message(sender_email=conn['sender_email'], sender_display=conn['sender_display'], **content)
    except Exception as e:
        logger.error('Send mail: message build failed: %s', e)
        return False

    if runner.takes_jobs():
        try:
            runner.enqueue_apart(MAIL_JOB, content)
            return True
        except Exception as e:
            logger.error('Send mail: job not stored (%s), sending in a thread', e.__class__.__name__)

    try:
        _deliver_async(app, message, recipient_list, conn)
    except Exception as e:
        logger.error('Send mail: async hand-off failed: %s', e)
        return False
    return True


def send_email(*, subject, html_body, text_body=None, recipients, inline_images=None, attachments=None):
    """Build a mail and hand it to a mail job, or to a thread. Return True on hand-off. Never raise."""
    try:
        app = current_app._get_current_object()
        return _dispatch(app, subject=subject, html_body=html_body, text_body=text_body,
                         recipients=recipients, inline_images=inline_images, attachments=attachments)
    except Exception as e:
        logger.error('Send mail: %s', e)
        return False


def send_mail(app, receiver_email, subject, message_html, message_text=None, attachments=None):
    """Legacy entry point. Wrap send_email with the given app."""
    try:
        if has_app_context():
            return _dispatch(app, subject=subject, html_body=message_html, text_body=message_text,
                             recipients=receiver_email, inline_images=None, attachments=attachments)
        with app.app_context():
            return _dispatch(app, subject=subject, html_body=message_html, text_body=message_text,
                             recipients=receiver_email, inline_images=None, attachments=attachments)
    except Exception as e:
        logger.error('Send mail: %s', e)
        return False
