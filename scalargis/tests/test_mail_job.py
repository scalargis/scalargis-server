import base64
import socketserver
import threading
import uuid
from datetime import timedelta

import pytest
from flask import Flask
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.database import db
from app.database.schema import create_runner_tables, db_schema
from app.models.portal import SiteSettings
from app.models.runner import Job
from app.runner import runner as core
from app.utils import mailing, utc_now
from instance import default

LINK = 'https://example.invalid/reset?token=tok-that-must-not-stay'


class Relay(socketserver.ThreadingTCPServer):
    """A local SMTP server that answers each recipient by the replies set on it and keeps the accepted mail."""

    daemon_threads = True

    def __init__(self):
        super().__init__(('127.0.0.1', 0), RelaySession)
        self.replies, self.mails, self.down = {}, [], False


class RelaySession(socketserver.StreamRequestHandler):
    def say(self, line):
        self.wfile.write((line + '\r\n').encode())

    def handle(self):
        if self.server.down:
            return
        self.say('220 relay')
        accepted = []
        while True:
            line = self.rfile.readline().decode().strip()
            verb = line[:4].upper()
            if not line:
                return
            if verb == 'QUIT':
                return self.say('221 bye')
            if verb == 'RCPT':
                address = line[line.index('<') + 1:line.index('>')]
                reply = self.server.replies.get(address, '250 ok')
                if reply.startswith('250'):
                    accepted.append(address)
                self.say(reply)
            elif verb == 'DATA':
                self.say('354 go')
                data = b''.join(iter(self.rfile.readline, b'.\r\n'))
                self.server.mails.append((accepted, data))
                self.say('250 queued')
            else:
                self.say('250 ok')


@pytest.fixture
def relay():
    server = Relay()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def database():
    url = make_url(default.SQLALCHEMY_DATABASE_URI)
    name = 'mailjob_test_' + uuid.uuid4().hex[:8]
    admin = create_engine(url.set(database='postgres'), isolation_level='AUTOCOMMIT')
    with admin.connect() as conn:
        conn.execute(text('create database ' + name))
    yield url.set(database=name)
    with admin.connect() as conn:
        conn.execute(text('drop database {0} with (force)'.format(name)))
    admin.dispose()


@pytest.fixture
def app(database, relay, monkeypatch):
    monkeypatch.setenv('RUNNER_MODE', 'external')
    flask_app = Flask('mail-job-test')
    flask_app.config.update(SQLALCHEMY_DATABASE_URI=database, SCALARGIS_SMTP_SERVER='127.0.0.1',
                            SCALARGIS_SMTP_PORT=relay.server_address[1],
                            SCALARGIS_SENDER_EMAIL='noreply@example.invalid')
    db.init_app(flask_app)
    with flask_app.app_context():
        with db.engine.begin() as conn:
            conn.execute(text('create schema ' + db_schema))
            SiteSettings.__table__.create(conn)
        create_runner_tables()
        yield flask_app
        db.session.remove()
        db.engine.dispose()


def send(*recipients, **more):
    assert mailing.send_email(subject='Reset', html_body='<a href="{0}">reset</a>'.format(LINK),
                              recipients=list(recipients), **more)


def work():
    """Run every job that is due, as one runner does."""
    while True:
        claimed = core.claim_job('test')
        if claimed is None:
            return
        core.run_job(claimed[0], 'test', claimed[1])


def jobs():
    db.session.rollback()
    return Job.query.order_by(Job.created_at).all()


def age(**values):
    Job.query.update({key: utc_now() - value for key, value in values.items()}, synchronize_session=False)
    db.session.commit()


def test_mail_survives_a_relay_outage_and_leaves_no_link_behind(app, relay, tmp_path):
    attached = tmp_path / 'a.bin'
    attached.write_bytes(bytes(range(256)))
    relay.down = True
    send('ana@example.invalid', attachments=[{'filepath': str(attached)}])
    attached.unlink()
    age(created_at=timedelta(hours=1))
    core.reap_lost_jobs()
    work()
    core.reap_lost_jobs()
    work()
    assert [(job.status, job.attempts) for job in jobs()] == [('waiting', 0)]

    relay.down = False
    age(next_try_at=timedelta(seconds=1))
    work()
    work()
    assert [accepted for accepted, _ in relay.mails] == [['ana@example.invalid']]
    assert base64.encodebytes(bytes(range(256))).split()[0] in relay.mails[0][1]
    assert [(job.status, job.payload) for job in jobs()] == [('done', {})]


def test_retry_goes_only_to_the_recipient_that_did_not_get_the_mail(app, relay):
    relay.replies = {'later@example.invalid': '450 later', 'gone@example.invalid': '550 no such user'}
    send('ana@example.invalid', 'later@example.invalid', 'gone@example.invalid')
    work()
    relay.replies = {}
    age(next_try_at=timedelta(seconds=1))
    work()
    assert [accepted for accepted, _ in relay.mails] == [['ana@example.invalid'], ['later@example.invalid']]
    assert jobs()[0].status == 'done'


def test_a_relay_that_hangs_up_on_one_recipient_loses_none(app, relay):
    relay.replies = {'busy@example.invalid': '421 closing'}
    send('ana@example.invalid', 'busy@example.invalid', 'rui@example.invalid')
    work()
    relay.replies = {}
    age(next_try_at=timedelta(seconds=1))
    work()
    assert [accepted for accepted, _ in relay.mails] == [
        ['ana@example.invalid', 'busy@example.invalid', 'rui@example.invalid']]


def test_job_that_fails_for_good_loses_its_payload(app, relay, caplog):
    relay.replies = {'gone@example.invalid': '550 no such user ' + LINK}
    send('gone@example.invalid')
    work()
    send('ana@example.invalid')
    Job.query.filter(Job.status == 'waiting').update({'created_at': utc_now() - timedelta(hours=25)})
    db.session.commit()
    core.reap_lost_jobs()
    assert [(job.status, job.payload) for job in jobs()] == [('failed', {}), ('failed', {})]
    assert not relay.mails
    assert 'tok-that-must-not-stay' not in caplog.text + ''.join(job.error for job in jobs())


def test_mail_goes_out_when_the_job_cannot_be_stored(app, relay, caplog):
    db.session.execute(text('drop table {0}.job'.format(db_schema)))
    db.session.commit()
    threads = set(threading.enumerate())
    send('ana@example.invalid')
    for thread in set(threading.enumerate()) - threads:
        thread.join(10)
    assert [accepted for accepted, _ in relay.mails] == [['ana@example.invalid']]
    assert 'tok-that-must-not-stay' not in caplog.text


def test_a_job_table_made_before_the_retries_gets_the_new_column(app, relay):
    db.session.execute(text('alter table {0}.job drop column next_try_at'.format(db_schema)))
    db.session.commit()
    create_runner_tables()
    send('ana@example.invalid')
    work()
    assert len(relay.mails) == 1
